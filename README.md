# Trading Knowledgebase System

Production-grade AI trading bot knowledgebase — authoritative single source of truth for all algorithmic trading intelligence.

## Architecture Overview

```
                    ┌─────────────────────────────────────────────┐
                    │              API Gateway (Kong)              │
                    │     OAuth 2.0 + MFA · TLS 1.3 · Rate Limit │
                    └───────────────────┬─────────────────────────┘
                                        │
          ┌─────────────────────────────┼──────────────────────────────┐
          │                             │                              │
   ┌──────▼──────┐           ┌──────────▼──────────┐      ┌──────────▼──────────┐
   │  Ingestion  │           │  Query Engine        │      │  ML Pipeline         │
   │  Service    │           │  (Arrow in-memory)   │      │  (MLflow + ONNX)     │
   │  gRPC+REST  │           │  < 50 µs SLA        │      │  Continuous training │
   └──────┬──────┘           └──────────┬──────────┘      └──────────┬──────────┘
          │                             │                              │
          └──────────────┬──────────────┘                             │
                         │                                            │
                ┌────────▼────────┐                                   │
                │  Kafka / MSK    │◄──────────────────────────────────┘
                │  (9 brokers,    │  CDC via Debezium
                │  exactly-once)  │
                └────────┬────────┘
                         │
          ┌──────────────┼──────────────┐
          │              │              │
   ┌──────▼──────┐  ┌────▼────┐  ┌─────▼──────┐
   │ TimescaleDB │  │ MLflow  │  │  Audit     │
   │ (sharded    │  │ Registry│  │  Ledger    │
   │  by symbol) │  │         │  │ (QLDB/PG)  │
   └─────────────┘  └─────────┘  └────────────┘
```

## Repository Structure

```
trading-kb/
├── shared/
│   ├── proto/market_data.proto      # Protobuf schemas (gRPC + Avro)
│   └── schemas/schema.sql           # TimescaleDB hypertables + continuous aggregates
│
├── services/
│   ├── ingestion/main.py            # Exactly-once ingest (REST + gRPC + WS listeners)
│   ├── query-engine/query_engine.py # Arrow cache, feature computation, circuit-breaker
│   ├── ml-pipeline/ml_pipeline.py   # MLflow registry, ONNX inference, A/B shadow testing
│   ├── backtesting/backtest_engine.py # PIT-correct replay, MiFID II / Reg-NMS checks
│   ├── audit/                       # Append-only ledger + OpenTelemetry emission
│   ├── strategy-registry/           # Versioned strategy definitions (content-addressed)
│   └── api-gateway/                 # Kong configuration + OAuth 2.0 policies
│
├── infrastructure/
│   ├── helm/values.yaml             # Kubernetes Helm chart (all services)
│   ├── terraform/aws/main.tf        # EKS, MSK, RDS, CloudHSM, S3, KMS
│   ├── terraform/gcp/               # GKE, Pub/Sub, Cloud SQL, Cloud HSM
│   └── terraform/azure/             # AKS, Event Hubs, Cosmos DB, Key Vault
│
├── dashboard/
│   └── TradingKB_Dashboard.jsx      # React dashboard (role-based, OAuth 2.0 + MFA)
│
└── tests/
    ├── unit/                        # pytest unit tests per service
    ├── integration/                 # Docker Compose + testcontainers
    └── load/locustfile.py           # 10M ev/s load scenarios
```

## Key Design Decisions

### 1. Exactly-Once Ingestion
- Kafka producer with `enable.idempotence=true` and `acks=all`
- Deduplication via SHA-256 content-addressed idempotency keys
- Dead-letter queue for poison messages with schema violations

### 2. Sub-50 µs Query Latency
- Apache Arrow columnar buffers in-process (zero-copy reads)
- Dirty-flag lazy recomputation of Arrow tables
- Circuit-breaker degrades to pre-computed historical medians at 500 ms staleness

### 3. Point-in-Time Backtest Correctness
- Every DB query anchored to `cutoff_ts` via `AND received_ts <= $4`
- TimescaleDB time-travel semantics prevent any look-ahead leak
- Synthetic latency injection (Gaussian, configurable µ/σ) to simulate live fill delays

### 4. Statistical Uplift Gating
- One-sided Welch's t-test (p < 0.05, δ ≥ 50 bps) before any model promotion
- A/B shadow deployment on live feeds without capital allocation
- Fully automated: candidate → shadow → production pipeline

### 5. Immutable Audit Trail
- PostgreSQL logical replication with append-only trigger enforcement
- SHA-256 diff hashes per record, rolling partition checksums
- OpenTelemetry structured logs → ELK (30-day hot) + S3 Glacier (7-year cold)

## Infrastructure Targets

| Metric | Target | Mechanism |
|--------|--------|-----------|
| Throughput | 10M events/sec | 9-broker MSK, 6–40 ingestion pods, HPA |
| E2E Latency | < 1 ms | Arrow cache, uvloop, connection pooling |
| Query p99 | < 50 µs | In-process Arrow, pre-computed features |
| Availability | 99.99% | Active-active multi-region, PDB, PodAntiAffinity |
| RPO | 0 | Synchronous Patroni replication + WAL archiving |
| RTO | < 30 s | Automated failover, readiness probes |
| Data Retention | 7 years | S3 lifecycle: Standard → IA → Glacier → Deep Archive |

## Security

- **Transport**: TLS 1.3 everywhere (enforced via NetworkPolicy + ssl_min_protocol_version)
- **At-rest**: AES-256 via AWS KMS (separate keys for EKS secrets, RDS, S3)
- **API Keys**: AWS CloudHSM — keys never touch application memory in plaintext
- **Secrets Management**: AWS Secrets Manager with automatic rotation
- **Access Control**: OAuth 2.0 + MFA, RBAC per namespace, NetworkPolicy default-deny
- **Compliance**: SOC-2 Type II, MiFID II, Reg-NMS, VPC Flow Logs (365-day retention)

## Running Locally (Docker Compose)

```bash
# Start all services (Kafka, TimescaleDB, ingestion, query engine)
docker compose up -d

# Apply DB schema
psql $DB_DSN -f shared/schemas/schema.sql

# Run load tests (requires locust)
pip install locust
locust -f tests/load/locustfile.py --host=http://localhost:8080 \
  --headless -u 100 -r 20 --run-time 2m

# Run unit tests
pytest tests/unit/ -v --cov=services
```

## Deploying to AWS

```bash
# 1. Provision infrastructure
cd infrastructure/terraform/aws
terraform init && terraform apply -var="environment=prod"

# 2. Configure kubectl
aws eks update-kubeconfig --name trading-kb --region us-east-1

# 3. Deploy Helm chart
helm upgrade --install trading-kb ./infrastructure/helm \
  -f infrastructure/helm/values.yaml \
  -f infrastructure/helm/values-prod.yaml \
  --namespace trading-kb --create-namespace

# 4. Apply DB schema
kubectl run schema-migration --image=trading-kb/db-migration:latest \
  --env="DB_DSN=$DB_DSN" --restart=Never
```
