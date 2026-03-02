# =============================================================================
# Trading Knowledgebase – Terraform AWS Module
# Provisions: EKS, RDS/TimescaleDB, MSK (Kafka), ElastiCache, S3, KMS, HSM
# =============================================================================

terraform {
  required_version = ">= 1.6"
  required_providers {
    aws        = { source = "hashicorp/aws", version = "~> 5.0" }
    kubernetes = { source = "hashicorp/kubernetes", version = "~> 2.0" }
    helm       = { source = "hashicorp/helm", version = "~> 2.0" }
  }

  backend "s3" {
    bucket         = "trading-kb-tfstate"
    key            = "prod/terraform.tfstate"
    region         = "us-east-1"
    encrypt        = true
    dynamodb_table = "trading-kb-tflock"
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = {
      Project     = "trading-kb"
      Environment = var.environment
      ManagedBy   = "terraform"
    }
  }
}

# ─── Variables ───────────────────────────────────────────────────────────────
variable "region"       { default = "us-east-1" }
variable "environment"  { default = "prod" }
variable "cluster_name" { default = "trading-kb" }
variable "vpc_cidr"     { default = "10.0.0.0/16" }
variable "az_count"     { default = 3 }

# ─── VPC ─────────────────────────────────────────────────────────────────────
module "vpc" {
  source  = "terraform-aws-modules/vpc/aws"
  version = "5.1.0"

  name = "${var.cluster_name}-vpc"
  cidr = var.vpc_cidr

  azs             = ["${var.region}a", "${var.region}b", "${var.region}c"]
  private_subnets = ["10.0.0.0/20", "10.0.16.0/20", "10.0.32.0/20"]
  public_subnets  = ["10.0.48.0/24", "10.0.49.0/24", "10.0.50.0/24"]
  database_subnets = ["10.0.51.0/24", "10.0.52.0/24", "10.0.53.0/24"]

  enable_nat_gateway     = true
  single_nat_gateway     = false   # one per AZ for HA
  enable_vpn_gateway     = false
  enable_dns_hostnames   = true
  enable_dns_support     = true

  # VPC Flow Logs for SOC-2 compliance
  enable_flow_log                      = true
  create_flow_log_cloudwatch_iam_role  = true
  create_flow_log_cloudwatch_log_group = true
  flow_log_cloudwatch_log_group_retention_in_days = 365
}

# ─── EKS Cluster ──────────────────────────────────────────────────────────────
module "eks" {
  source  = "terraform-aws-modules/eks/aws"
  version = "20.0.0"

  cluster_name    = var.cluster_name
  cluster_version = "1.30"

  vpc_id                   = module.vpc.vpc_id
  subnet_ids               = module.vpc.private_subnets
  control_plane_subnet_ids = module.vpc.private_subnets

  cluster_endpoint_private_access = true
  cluster_endpoint_public_access  = false  # VPN only

  # Encryption for etcd secrets
  cluster_encryption_config = {
    resources        = ["secrets"]
    provider_key_arn = aws_kms_key.eks_secrets.arn
  }

  cluster_addons = {
    coredns            = { most_recent = true }
    kube-proxy         = { most_recent = true }
    vpc-cni            = { most_recent = true }
    aws-ebs-csi-driver = { most_recent = true }
  }

  eks_managed_node_groups = {
    # General workload nodes
    general = {
      instance_types = ["m6i.4xlarge"]
      min_size       = 6
      max_size       = 30
      desired_size   = 9
      disk_size      = 100
      labels         = { dedicated = "general" }
    }

    # Strategy engine nodes – co-located with query engine
    strategy = {
      instance_types = ["c6i.8xlarge"]
      min_size       = 4
      max_size       = 20
      desired_size   = 6
      disk_size      = 200
      labels         = { dedicated = "strategy" }
      taints         = [{ key = "dedicated", value = "strategy", effect = "NO_SCHEDULE" }]
    }

    # ML training nodes with GPU
    ml = {
      instance_types = ["p3.2xlarge"]
      min_size       = 0
      max_size       = 8
      desired_size   = 2
      disk_size      = 500
      labels         = { dedicated = "ml" }
      taints         = [{ key = "nvidia.com/gpu", value = "true", effect = "NO_SCHEDULE" }]
    }
  }
}

# ─── KMS Keys ─────────────────────────────────────────────────────────────────
resource "aws_kms_key" "eks_secrets" {
  description             = "EKS cluster secrets encryption"
  deletion_window_in_days = 30
  enable_key_rotation     = true
}

resource "aws_kms_key" "rds" {
  description             = "RDS / TimescaleDB AES-256 encryption at rest"
  deletion_window_in_days = 30
  enable_key_rotation     = true
}

resource "aws_kms_key" "s3" {
  description             = "S3 data lake encryption"
  deletion_window_in_days = 30
  enable_key_rotation     = true
}

# ─── RDS (TimescaleDB via custom parameter group) ────────────────────────────
resource "aws_db_subnet_group" "main" {
  name       = "${var.cluster_name}-db"
  subnet_ids = module.vpc.database_subnets
}

resource "aws_db_parameter_group" "timescaledb" {
  name   = "${var.cluster_name}-tsdb-pg15"
  family = "postgres15"
  parameter {
    name  = "shared_preload_libraries"
    value = "timescaledb,pg_stat_statements"
  }
  parameter { name = "timescaledb.max_background_workers"; value = "16" }
  parameter { name = "work_mem";                           value = "256MB" }
  parameter { name = "maintenance_work_mem";               value = "2GB" }
  parameter { name = "wal_level";                          value = "logical" }
  parameter { name = "max_wal_senders";                    value = "20" }
  parameter { name = "ssl";                                value = "on" }
  parameter { name = "ssl_min_protocol_version";           value = "TLSv1.3" }
}

resource "aws_rds_cluster" "timescaledb" {
  cluster_identifier     = "${var.cluster_name}-tsdb"
  engine                 = "aurora-postgresql"
  engine_version         = "15.4"
  database_name          = "trading_kb"
  master_username        = "tsadmin"
  manage_master_user_password = true   # Secrets Manager

  storage_encrypted   = true
  kms_key_id          = aws_kms_key.rds.arn
  db_subnet_group_name = aws_db_subnet_group.main.name

  backup_retention_period      = 35
  preferred_backup_window      = "02:00-03:00"
  preferred_maintenance_window = "sun:04:00-sun:05:00"
  deletion_protection          = true
  skip_final_snapshot          = false
  final_snapshot_identifier    = "${var.cluster_name}-final-snapshot"

  enabled_cloudwatch_logs_exports = ["postgresql"]

  # Multi-region replication (global cluster) for RPO = 0
  # global_cluster_identifier = aws_rds_global_cluster.main.id
}

resource "aws_rds_cluster_instance" "timescaledb" {
  count                = 3   # 1 writer + 2 readers
  cluster_identifier   = aws_rds_cluster.timescaledb.id
  instance_class       = "db.r7g.4xlarge"
  engine               = aws_rds_cluster.timescaledb.engine
  engine_version       = aws_rds_cluster.timescaledb.engine_version
  db_parameter_group_name = aws_db_parameter_group.timescaledb.name
  performance_insights_enabled = true
  monitoring_interval  = 1    # Enhanced Monitoring
  auto_minor_version_upgrade = false
}

# ─── MSK (Managed Kafka) ──────────────────────────────────────────────────────
resource "aws_msk_cluster" "main" {
  cluster_name           = "${var.cluster_name}-kafka"
  kafka_version          = "3.6.0"
  number_of_broker_nodes = 9   # 3 per AZ

  broker_node_group_info {
    instance_type  = "kafka.m5.4xlarge"
    client_subnets = module.vpc.private_subnets
    storage_info {
      ebs_storage_info {
        volume_size            = 2048
        provisioned_throughput { enabled = true; volume_throughput = 1000 }
      }
    }
  }

  encryption_info {
    encryption_in_transit {
      client_broker = "TLS"
      in_cluster    = true
    }
    encryption_at_rest_kms_key_arn = aws_kms_key.s3.arn
  }

  configuration_info {
    arn      = aws_msk_configuration.main.arn
    revision = aws_msk_configuration.main.latest_revision
  }

  open_monitoring {
    prometheus {
      jmx_exporter  { enabled_in_broker = true }
      node_exporter { enabled_in_broker = true }
    }
  }

  logging_info {
    broker_logs {
      cloudwatch_logs { enabled = true; log_group = "/msk/${var.cluster_name}" }
      s3 { enabled = true; bucket = aws_s3_bucket.data_lake.id; prefix = "kafka-logs/" }
    }
  }
}

resource "aws_msk_configuration" "main" {
  name = "${var.cluster_name}-kafka-config"
  server_properties = <<-EOT
    auto.create.topics.enable=false
    default.replication.factor=3
    min.insync.replicas=2
    log.retention.hours=168
    compression.type=lz4
    enable.idempotence=true
    max.message.bytes=10485760
    log.cleanup.policy=delete
    transaction.state.log.replication.factor=3
    transaction.state.log.min.isr=2
  EOT
}

# ─── S3 Data Lake ─────────────────────────────────────────────────────────────
resource "aws_s3_bucket" "data_lake" {
  bucket        = "${var.cluster_name}-data-lake-${var.region}"
  force_destroy = false
}

resource "aws_s3_bucket_versioning" "data_lake" {
  bucket = aws_s3_bucket.data_lake.id
  versioning_configuration { status = "Enabled" }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "data_lake" {
  bucket = aws_s3_bucket.data_lake.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = aws_kms_key.s3.arn
    }
    bucket_key_enabled = true
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "data_lake" {
  bucket = aws_s3_bucket.data_lake.id
  rule {
    id     = "hot-warm-cold"
    status = "Enabled"
    transition { days = 30;   storage_class = "STANDARD_IA" }
    transition { days = 90;   storage_class = "GLACIER_IR" }
    transition { days = 365;  storage_class = "DEEP_ARCHIVE" }
    expiration { days = 2555 }  # 7 years regulatory
  }
}

# ─── CloudHSM (for API key management) ───────────────────────────────────────
resource "aws_cloudhsm_v2_cluster" "main" {
  hsm_type   = "hsm1.medium"
  subnet_ids = [module.vpc.private_subnets[0]]
}

resource "aws_cloudhsm_v2_hsm" "main" {
  cluster_id = aws_cloudhsm_v2_cluster.main.cluster_id
}

# ─── Outputs ──────────────────────────────────────────────────────────────────
output "eks_cluster_endpoint"   { value = module.eks.cluster_endpoint }
output "kafka_bootstrap_brokers" { value = aws_msk_cluster.main.bootstrap_brokers_tls }
output "db_cluster_endpoint"    { value = aws_rds_cluster.timescaledb.endpoint }
output "s3_data_lake_bucket"    { value = aws_s3_bucket.data_lake.id }
