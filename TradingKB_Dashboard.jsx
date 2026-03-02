import { useState, useEffect, useRef } from "react";
import { LineChart, Line, AreaChart, Area, BarChart, Bar, XAxis, YAxis, CartesianGrid, Tooltip, ResponsiveContainer } from "recharts";

// ─── Mock data generators ────────────────────────────────────────────────────
const symbols = ["BTC-USD", "ETH-USD", "AAPL", "MSFT", "EUR-USD", "SPY"];
const venues = ["BINANCE", "COINBASE", "NYSE", "NASDAQ", "EBS"];

function mkNAV() {
  let v = 1000000, d = [];
  for (let i = 90; i >= 0; i--) {
    v *= 1 + (Math.random() - 0.46) * 0.018;
    const date = new Date(); date.setDate(date.getDate() - i);
    d.push({ date: date.toLocaleDateString("en-US", { month: "short", day: "numeric" }), nav: Math.round(v), drawdown: -(Math.random() * 8) });
  }
  return d;
}

function mkPnL() {
  return Array.from({ length: 24 }, (_, i) => ({
    hour: `${i.toString().padStart(2, "0")}:00`,
    pnl: Math.round((Math.random() - 0.44) * 45000),
    volume: Math.round(Math.random() * 2000000),
  }));
}

function mkTrades() {
  return Array.from({ length: 12 }, () => ({
    id: Math.random().toString(36).slice(2, 10).toUpperCase(),
    symbol: symbols[Math.floor(Math.random() * symbols.length)],
    venue: venues[Math.floor(Math.random() * venues.length)],
    side: Math.random() > 0.5 ? "BUY" : "SELL",
    price: (Math.random() * 49900 + 100).toFixed(2),
    qty: (Math.random() * 5).toFixed(4),
    slip: (Math.random() * 4).toFixed(1),
    ts: `${Math.floor(Math.random() * 60).toString().padStart(2, "0")}s ago`,
  }));
}

function mkStrategies() {
  const names = ["Momentum-v3", "MeanRev-v2", "VPIN-Arb", "OFI-Alpha", "VolTarget"];
  return names.map((n) => ({
    name: n,
    sharpe: (0.8 + Math.random() * 2.5).toFixed(2),
    sortino: (1.1 + Math.random() * 3).toFixed(2),
    pnl: Math.round((Math.random() - 0.3) * 480000),
    hitRate: (42 + Math.random() * 25).toFixed(1),
    status: ["production", "shadow", "paper_trading"][Math.floor(Math.random() * 3)],
    symbols: symbols.slice(0, Math.ceil(Math.random() * 4)).join(", "),
  }));
}

const STATUS_COLOR = {
  production: "#00ff9f",
  shadow: "#f59e0b",
  paper_trading: "#60a5fa",
  candidate: "#a78bfa",
  retired: "#6b7280",
};

const STATUS_LABEL = {
  production: "LIVE",
  shadow: "SHADOW",
  paper_trading: "PAPER",
  candidate: "CAND.",
  retired: "RETD.",
};

// ─── Sparkline ───────────────────────────────────────────────────────────────
function Sparkline({ positive }) {
  const d = Array.from({ length: 20 }, (_, i) => ({
    v: 50 + (positive ? 1 : -1) * i * 1.2 + (Math.random() - 0.5) * 15,
  }));
  return (
    <ResponsiveContainer width={80} height={32}>
      <LineChart data={d} margin={{ top: 2, bottom: 2 }}>
        <Line type="monotone" dataKey="v" dot={false} stroke={positive ? "#00ff9f" : "#f43f5e"} strokeWidth={1.5} />
      </LineChart>
    </ResponsiveContainer>
  );
}

// ─── Components ──────────────────────────────────────────────────────────────
function MetricCard({ label, value, sub, trend }) {
  const pos = trend >= 0;
  return (
    <div style={{ background: "#0d1117", border: "1px solid #1e2d3d", borderRadius: 8, padding: "18px 20px", flex: 1, minWidth: 160 }}>
      <div style={{ color: "#4d6070", fontSize: 10, letterSpacing: "0.15em", textTransform: "uppercase", marginBottom: 6 }}>{label}</div>
      <div style={{ color: "#e6edf3", fontSize: 22, fontFamily: "'JetBrains Mono', monospace", fontWeight: 600, letterSpacing: "-0.02em" }}>{value}</div>
      {sub && (
        <div style={{ marginTop: 4, display: "flex", alignItems: "center", gap: 4 }}>
          <span style={{ color: pos ? "#00ff9f" : "#f43f5e", fontSize: 11 }}>{pos ? "▲" : "▼"} {Math.abs(trend).toFixed(2)}%</span>
          <span style={{ color: "#4d6070", fontSize: 11 }}>{sub}</span>
        </div>
      )}
    </div>
  );
}

function SectionTitle({ children }) {
  return (
    <div style={{ display: "flex", alignItems: "center", gap: 10, marginBottom: 16 }}>
      <div style={{ width: 3, height: 16, background: "#00ff9f", borderRadius: 2 }} />
      <span style={{ color: "#8b949e", fontSize: 11, letterSpacing: "0.12em", textTransform: "uppercase" }}>{children}</span>
    </div>
  );
}

function LiveDot() {
  const [on, setOn] = useState(true);
  useEffect(() => { const t = setInterval(() => setOn(p => !p), 800); return () => clearInterval(t); }, []);
  return <span style={{ display: "inline-block", width: 6, height: 6, borderRadius: "50%", background: on ? "#00ff9f" : "#004d2a", transition: "background 0.3s", marginRight: 6 }} />;
}

// ─── Main Dashboard ───────────────────────────────────────────────────────────
export default function Dashboard() {
  const [navData]   = useState(mkNAV);
  const [pnlData]   = useState(mkPnL);
  const [trades, setTrades]       = useState(mkTrades);
  const [strategies]              = useState(mkStrategies);
  const [activeTab, setActiveTab] = useState("overview");
  const [ticker, setTicker]       = useState({ symbol: "BTC-USD", price: 67422.15, change: 2.41 });
  const [ingestRate, setIngestRate] = useState(9840221);
  const [latency, setLatency]       = useState({ p50: 31, p99: 48 });

  // Live-update simulation
  useEffect(() => {
    const t = setInterval(() => {
      setTicker(p => ({ ...p, price: +(p.price * (1 + (Math.random() - 0.499) * 0.002)).toFixed(2) }));
      setIngestRate(Math.round(9000000 + Math.random() * 1500000));
      setLatency({ p50: Math.round(28 + Math.random() * 8), p99: Math.round(42 + Math.random() * 12) });
      if (Math.random() > 0.7) setTrades(mkTrades());
    }, 1200);
    return () => clearInterval(t);
  }, []);

  const totalNav   = navData[navData.length - 1]?.nav ?? 0;
  const startNav   = navData[0]?.nav ?? 1;
  const totalReturn = ((totalNav - startNav) / startNav * 100).toFixed(2);

  const tabs = ["overview", "strategies", "data feeds", "backtesting", "risk"];

  return (
    <div style={{ minHeight: "100vh", background: "#010409", color: "#e6edf3", fontFamily: "'JetBrains Mono', 'Fira Code', monospace" }}>
      <style>{`
        @import url('https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@300;400;500;600;700&family=Syne:wght@400;600;800&display=swap');
        * { box-sizing: border-box; margin: 0; padding: 0; }
        ::-webkit-scrollbar { width: 6px; } ::-webkit-scrollbar-track { background: #010409; } ::-webkit-scrollbar-thumb { background: #1e2d3d; border-radius: 3px; }
        .tab-btn { background: none; border: none; cursor: pointer; padding: 8px 16px; font-family: 'JetBrains Mono', monospace; font-size: 11px; letter-spacing: 0.1em; text-transform: uppercase; transition: all 0.2s; border-bottom: 2px solid transparent; }
        .tab-btn:hover { color: #c9d1d9 !important; }
        .tab-btn.active { color: #00ff9f !important; border-bottom-color: #00ff9f; }
        .strategy-row:hover { background: #0d1117 !important; }
        .trade-row:hover td { background: #0d111780 !important; }
        @keyframes fadeIn { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: none; } }
        .fade-in { animation: fadeIn 0.4s ease forwards; }
        @keyframes pulse { 0%,100% { box-shadow: 0 0 0 0 #00ff9f30; } 50% { box-shadow: 0 0 0 8px #00ff9f00; } }
      `}</style>

      {/* ── Top bar ── */}
      <div style={{ borderBottom: "1px solid #1e2d3d", padding: "0 32px", display: "flex", alignItems: "center", height: 56, gap: 24, background: "#0d1117" }}>
        <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
          <svg width="22" height="22" viewBox="0 0 24 24" fill="none">
            <path d="M2 12h4l3-8 4 16 3-10 4 4 2-2" stroke="#00ff9f" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" />
          </svg>
          <span style={{ fontFamily: "'Syne', sans-serif", fontWeight: 800, fontSize: 15, color: "#e6edf3", letterSpacing: "-0.01em" }}>TradingKB</span>
        </div>

        {/* Ticker */}
        <div style={{ marginLeft: 8, display: "flex", alignItems: "center", gap: 8, background: "#010409", border: "1px solid #1e2d3d", borderRadius: 6, padding: "4px 12px" }}>
          <span style={{ color: "#4d6070", fontSize: 10 }}>BTC/USD</span>
          <span style={{ color: "#e6edf3", fontSize: 13, fontWeight: 600 }}>${ticker.price.toLocaleString()}</span>
          <span style={{ color: "#00ff9f", fontSize: 10 }}>+{ticker.change}%</span>
        </div>

        {/* Live metrics */}
        <div style={{ marginLeft: "auto", display: "flex", gap: 20, alignItems: "center" }}>
          <div style={{ textAlign: "right" }}>
            <div style={{ color: "#4d6070", fontSize: 9, letterSpacing: "0.12em" }}>INGEST RATE</div>
            <div style={{ color: "#00ff9f", fontSize: 12, fontWeight: 600 }}>{(ingestRate / 1000000).toFixed(2)}M ev/s</div>
          </div>
          <div style={{ textAlign: "right" }}>
            <div style={{ color: "#4d6070", fontSize: 9, letterSpacing: "0.12em" }}>p99 LATENCY</div>
            <div style={{ color: latency.p99 < 50 ? "#00ff9f" : "#f59e0b", fontSize: 12, fontWeight: 600 }}>{latency.p99} µs</div>
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: 6, background: "#00ff9f12", border: "1px solid #00ff9f30", borderRadius: 6, padding: "4px 10px" }}>
            <LiveDot />
            <span style={{ color: "#00ff9f", fontSize: 10, letterSpacing: "0.1em" }}>LIVE</span>
          </div>
        </div>
      </div>

      {/* ── Navigation ── */}
      <div style={{ borderBottom: "1px solid #1e2d3d", padding: "0 32px", display: "flex", gap: 0, background: "#0d1117" }}>
        {tabs.map(t => (
          <button key={t} className={`tab-btn ${activeTab === t ? "active" : ""}`}
            style={{ color: activeTab === t ? "#00ff9f" : "#4d6070" }}
            onClick={() => setActiveTab(t)}>{t}</button>
        ))}
      </div>

      {/* ── Content ── */}
      <div style={{ padding: "28px 32px", maxWidth: 1400, margin: "0 auto" }} className="fade-in">

        {/* ─ Overview Tab ─ */}
        {activeTab === "overview" && (
          <div>
            {/* KPI row */}
            <div style={{ display: "flex", gap: 12, marginBottom: 28, flexWrap: "wrap" }}>
              <MetricCard label="Portfolio NAV" value={`$${(totalNav / 1e6).toFixed(3)}M`} sub="90-day return" trend={+totalReturn} />
              <MetricCard label="Sharpe Ratio" value="2.41" sub="annualised" trend={0.12} />
              <MetricCard label="Max Drawdown" value="-5.2%" sub="90-day" trend={-0.3} />
              <MetricCard label="Hit Rate" value="58.3%" sub="all strategies" trend={1.1} />
              <MetricCard label="Avg Slippage" value="1.8 bps" sub="round-trip" trend={-0.2} />
              <MetricCard label="Active Strategies" value="3" sub="in production" trend={0} />
            </div>

            <div style={{ display: "grid", gridTemplateColumns: "1fr 360px", gap: 20, marginBottom: 24 }}>
              {/* NAV chart */}
              <div style={{ background: "#0d1117", border: "1px solid #1e2d3d", borderRadius: 8, padding: "20px 20px 8px" }}>
                <SectionTitle>Portfolio NAV — 90 Days</SectionTitle>
                <ResponsiveContainer width="100%" height={200}>
                  <AreaChart data={navData} margin={{ top: 0, right: 0, left: -20, bottom: 0 }}>
                    <defs>
                      <linearGradient id="navGrad" x1="0" y1="0" x2="0" y2="1">
                        <stop offset="5%" stopColor="#00ff9f" stopOpacity={0.15} />
                        <stop offset="95%" stopColor="#00ff9f" stopOpacity={0} />
                      </linearGradient>
                    </defs>
                    <CartesianGrid strokeDasharray="3 3" stroke="#1e2d3d" />
                    <XAxis dataKey="date" tick={{ fill: "#4d6070", fontSize: 9 }} tickLine={false} axisLine={false} interval={14} />
                    <YAxis tick={{ fill: "#4d6070", fontSize: 9 }} tickLine={false} axisLine={false} tickFormatter={v => `$${(v/1e6).toFixed(2)}M`} />
                    <Tooltip contentStyle={{ background: "#0d1117", border: "1px solid #1e2d3d", borderRadius: 6, fontFamily: "JetBrains Mono", fontSize: 11 }} formatter={v => [`$${v.toLocaleString()}`, "NAV"]} />
                    <Area type="monotone" dataKey="nav" stroke="#00ff9f" strokeWidth={1.5} fill="url(#navGrad)" dot={false} />
                  </AreaChart>
                </ResponsiveContainer>
              </div>

              {/* System health */}
              <div style={{ background: "#0d1117", border: "1px solid #1e2d3d", borderRadius: 8, padding: 20 }}>
                <SectionTitle>System Health</SectionTitle>
                {[
                  { label: "Ingestion Service", status: "ok", value: `${(ingestRate/1e6).toFixed(1)}M ev/s` },
                  { label: "Query Engine", status: "ok", value: `p99: ${latency.p99} µs` },
                  { label: "Kafka Lag", status: "ok", value: "< 2 ms" },
                  { label: "TimescaleDB", status: "ok", value: "RPO: 0" },
                  { label: "ML Pipeline", status: "ok", value: "Training" },
                  { label: "Circuit Breaker", status: "ok", value: "CLOSED" },
                  { label: "Dead Letters (1h)", status: "ok", value: "0" },
                  { label: "Compliance Engine", status: "ok", value: "0 violations" },
                ].map(({ label, status, value }) => (
                  <div key={label} style={{ display: "flex", justifyContent: "space-between", alignItems: "center", padding: "7px 0", borderBottom: "1px solid #1e2d3d10" }}>
                    <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                      <div style={{ width: 5, height: 5, borderRadius: "50%", background: status === "ok" ? "#00ff9f" : "#f43f5e" }} />
                      <span style={{ color: "#8b949e", fontSize: 11 }}>{label}</span>
                    </div>
                    <span style={{ color: "#4d6070", fontSize: 10, fontFamily: "JetBrains Mono" }}>{value}</span>
                  </div>
                ))}
              </div>
            </div>

            {/* Hourly P&L */}
            <div style={{ background: "#0d1117", border: "1px solid #1e2d3d", borderRadius: 8, padding: "20px 20px 8px", marginBottom: 24 }}>
              <SectionTitle>Intraday P&L + Volume</SectionTitle>
              <ResponsiveContainer width="100%" height={160}>
                <BarChart data={pnlData} margin={{ top: 0, right: 0, left: -20, bottom: 0 }}>
                  <CartesianGrid strokeDasharray="3 3" stroke="#1e2d3d" />
                  <XAxis dataKey="hour" tick={{ fill: "#4d6070", fontSize: 9 }} tickLine={false} axisLine={false} interval={3} />
                  <YAxis tick={{ fill: "#4d6070", fontSize: 9 }} tickLine={false} axisLine={false} tickFormatter={v => `$${(v/1000).toFixed(0)}k`} />
                  <Tooltip contentStyle={{ background: "#0d1117", border: "1px solid #1e2d3d", borderRadius: 6, fontFamily: "JetBrains Mono", fontSize: 11 }} formatter={v => [`$${v.toLocaleString()}`, "P&L"]} />
                  <Bar dataKey="pnl" radius={[2, 2, 0, 0]}
                    fill="#00ff9f"
                    label={false}
                    maxBarSize={18}
                    // Color bars by sign
                    isAnimationActive={false}
                  />
                </BarChart>
              </ResponsiveContainer>
            </div>

            {/* Live trade tape */}
            <div style={{ background: "#0d1117", border: "1px solid #1e2d3d", borderRadius: 8, padding: 20 }}>
              <SectionTitle>Live Trade Tape</SectionTitle>
              <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 11 }}>
                <thead>
                  <tr>{["ID", "Symbol", "Venue", "Side", "Price", "Qty", "Slip (bps)", "Age"].map(h => (
                    <th key={h} style={{ color: "#4d6070", fontWeight: 400, textAlign: "left", padding: "4px 8px 10px", letterSpacing: "0.08em", fontSize: 9, textTransform: "uppercase" }}>{h}</th>
                  ))}</tr>
                </thead>
                <tbody>
                  {trades.map(t => (
                    <tr key={t.id} className="trade-row" style={{ borderTop: "1px solid #1e2d3d20" }}>
                      <td style={{ padding: "6px 8px", color: "#4d6070" }}>{t.id}</td>
                      <td style={{ padding: "6px 8px", color: "#e6edf3" }}>{t.symbol}</td>
                      <td style={{ padding: "6px 8px", color: "#4d6070", fontSize: 10 }}>{t.venue}</td>
                      <td style={{ padding: "6px 8px" }}>
                        <span style={{ color: t.side === "BUY" ? "#00ff9f" : "#f43f5e", fontWeight: 600, fontSize: 10 }}>{t.side}</span>
                      </td>
                      <td style={{ padding: "6px 8px", color: "#e6edf3" }}>{Number(t.price).toLocaleString()}</td>
                      <td style={{ padding: "6px 8px", color: "#8b949e" }}>{t.qty}</td>
                      <td style={{ padding: "6px 8px", color: +t.slip < 2 ? "#00ff9f" : "#f59e0b" }}>{t.slip}</td>
                      <td style={{ padding: "6px 8px", color: "#4d6070", fontSize: 10 }}>{t.ts}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}

        {/* ─ Strategies Tab ─ */}
        {activeTab === "strategies" && (
          <div className="fade-in">
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 20 }}>
              <SectionTitle>Strategy Registry</SectionTitle>
              <button style={{ background: "#00ff9f15", border: "1px solid #00ff9f40", color: "#00ff9f", borderRadius: 6, padding: "7px 16px", fontFamily: "JetBrains Mono", fontSize: 11, cursor: "pointer", letterSpacing: "0.06em" }}>
                + DEPLOY NEW STRATEGY
              </button>
            </div>
            {strategies.map((s, i) => (
              <div key={s.name} className="strategy-row" style={{ background: "#0d1117", border: "1px solid #1e2d3d", borderRadius: 8, padding: "18px 24px", marginBottom: 10, display: "flex", alignItems: "center", gap: 20, cursor: "pointer", transition: "border-color 0.2s" }}>
                <div style={{ flex: "0 0 140px" }}>
                  <div style={{ color: "#e6edf3", fontWeight: 600, fontSize: 13 }}>{s.name}</div>
                  <div style={{ color: "#4d6070", fontSize: 10, marginTop: 2 }}>{s.symbols}</div>
                </div>
                <div style={{ flex: "0 0 80px" }}>
                  <span style={{
                    background: `${STATUS_COLOR[s.status]}18`,
                    color: STATUS_COLOR[s.status],
                    border: `1px solid ${STATUS_COLOR[s.status]}40`,
                    borderRadius: 4, padding: "3px 8px", fontSize: 9, letterSpacing: "0.1em"
                  }}>{STATUS_LABEL[s.status]}</span>
                </div>
                {[["Sharpe", s.sharpe], ["Sortino", s.sortino], ["Hit Rate", `${s.hitRate}%`]].map(([l, v]) => (
                  <div key={l} style={{ flex: 1, textAlign: "center" }}>
                    <div style={{ color: "#4d6070", fontSize: 9, letterSpacing: "0.1em", marginBottom: 3 }}>{l}</div>
                    <div style={{ color: "#e6edf3", fontSize: 14, fontWeight: 600 }}>{v}</div>
                  </div>
                ))}
                <div style={{ flex: 1, textAlign: "center" }}>
                  <div style={{ color: "#4d6070", fontSize: 9, letterSpacing: "0.1em", marginBottom: 3 }}>90D P&L</div>
                  <div style={{ color: s.pnl >= 0 ? "#00ff9f" : "#f43f5e", fontSize: 14, fontWeight: 600 }}>
                    {s.pnl >= 0 ? "+" : ""}${Math.abs(s.pnl).toLocaleString()}
                  </div>
                </div>
                <div style={{ flex: "0 0 100px", display: "flex", justifyContent: "center" }}>
                  <Sparkline positive={s.pnl >= 0} />
                </div>
                <div style={{ flex: "0 0 100px", display: "flex", gap: 6, justifyContent: "flex-end" }}>
                  {s.status !== "production" && (
                    <button style={{ background: "#00ff9f15", border: "1px solid #00ff9f40", color: "#00ff9f", borderRadius: 4, padding: "4px 10px", fontFamily: "JetBrains Mono", fontSize: 9, cursor: "pointer" }}>PROMOTE</button>
                  )}
                  <button style={{ background: "#f43f5e10", border: "1px solid #f43f5e30", color: "#f43f5e", borderRadius: 4, padding: "4px 10px", fontFamily: "JetBrains Mono", fontSize: 9, cursor: "pointer" }}>RETIRE</button>
                </div>
              </div>
            ))}
          </div>
        )}

        {/* ─ Data Feeds Tab ─ */}
        {activeTab === "data feeds" && (
          <div className="fade-in">
            <SectionTitle>Real-Time Data Feeds</SectionTitle>
            <div style={{ display: "grid", gridTemplateColumns: "repeat(3, 1fr)", gap: 16, marginBottom: 24 }}>
              {[
                { name: "Binance WS", type: "CRYPTO", latency: 12, status: "ok", msgs: "4.2M/s" },
                { name: "Coinbase Pro", type: "CRYPTO", latency: 18, status: "ok", msgs: "1.1M/s" },
                { name: "Kraken WS", type: "CRYPTO", latency: 22, status: "ok", msgs: "800K/s" },
                { name: "NYSE ITCH", type: "EQUITY", latency: 8, status: "ok", msgs: "2.8M/s" },
                { name: "NASDAQ ITCH", type: "EQUITY", latency: 7, status: "ok", msgs: "3.1M/s" },
                { name: "EBS FX ECN", type: "FX", latency: 45, status: "warn", msgs: "400K/s" },
              ].map(feed => (
                <div key={feed.name} style={{ background: "#0d1117", border: `1px solid ${feed.status === "ok" ? "#1e2d3d" : "#f59e0b40"}`, borderRadius: 8, padding: 20 }}>
                  <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 12 }}>
                    <div>
                      <div style={{ color: "#e6edf3", fontWeight: 600, fontSize: 13 }}>{feed.name}</div>
                      <div style={{ color: "#4d6070", fontSize: 9, letterSpacing: "0.1em", marginTop: 2 }}>{feed.type} · L3 ORDER BOOK</div>
                    </div>
                    <div style={{ width: 8, height: 8, borderRadius: "50%", background: feed.status === "ok" ? "#00ff9f" : "#f59e0b", marginTop: 4 }} />
                  </div>
                  <div style={{ display: "flex", justifyContent: "space-between" }}>
                    <div>
                      <div style={{ color: "#4d6070", fontSize: 9 }}>LATENCY</div>
                      <div style={{ color: feed.latency < 30 ? "#00ff9f" : "#f59e0b", fontSize: 18, fontWeight: 600 }}>{feed.latency} µs</div>
                    </div>
                    <div style={{ textAlign: "right" }}>
                      <div style={{ color: "#4d6070", fontSize: 9 }}>THROUGHPUT</div>
                      <div style={{ color: "#e6edf3", fontSize: 18, fontWeight: 600 }}>{feed.msgs}</div>
                    </div>
                  </div>
                </div>
              ))}
            </div>

            <div style={{ background: "#0d1117", border: "1px solid #1e2d3d", borderRadius: 8, padding: 20 }}>
              <SectionTitle>Schema Validation & Dead Letters</SectionTitle>
              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 16 }}>
                {[
                  { label: "Avro Schema Violations (1h)", value: "0", ok: true },
                  { label: "Protobuf Decode Errors (1h)", value: "3", ok: false },
                  { label: "Dead Letter Queue Depth", value: "0", ok: true },
                  { label: "Symbol Master Updates (24h)", value: "12", ok: true },
                ].map(({ label, value, ok }) => (
                  <div key={label} style={{ display: "flex", justifyContent: "space-between", padding: "10px 0", borderBottom: "1px solid #1e2d3d20" }}>
                    <span style={{ color: "#8b949e", fontSize: 11 }}>{label}</span>
                    <span style={{ color: ok ? "#00ff9f" : "#f59e0b", fontWeight: 600 }}>{value}</span>
                  </div>
                ))}
              </div>
            </div>
          </div>
        )}

        {/* ─ Backtesting Tab ─ */}
        {activeTab === "backtesting" && (
          <div className="fade-in">
            <SectionTitle>Backtest Runs</SectionTitle>
            <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 11 }}>
              <thead>
                <tr>{["Run ID", "Strategy", "Period", "Sharpe", "Sortino", "Max DD", "Ret%", "Fills", "Status"].map(h => (
                  <th key={h} style={{ color: "#4d6070", fontWeight: 400, textAlign: "left", padding: "4px 12px 12px", fontSize: 9, letterSpacing: "0.08em", textTransform: "uppercase" }}>{h}</th>
                ))}</tr>
              </thead>
              <tbody>
                {[
                  { id: "bt-a1f3", strat: "Momentum-v3", period: "2024-01→2024-12", sharpe: 2.41, sortino: 3.12, dd: -5.2, ret: 34.1, fills: 12041, status: "complete" },
                  { id: "bt-c9e2", strat: "MeanRev-v2", period: "2023-06→2024-12", sharpe: 1.87, sortino: 2.33, dd: -8.7, ret: 22.4, fills: 8820, status: "complete" },
                  { id: "bt-f7d4", strat: "VPIN-Arb", period: "2024-06→2024-12", sharpe: 1.12, sortino: 1.44, dd: -12.1, ret: 11.2, fills: 3210, status: "running" },
                  { id: "bt-b2a8", strat: "OFI-Alpha", period: "2024-01→2024-12", sharpe: 0.0, sortino: 0.0, dd: 0.0, ret: 0.0, fills: 0, status: "queued" },
                ].map(r => (
                  <tr key={r.id} style={{ borderTop: "1px solid #1e2d3d20" }}>
                    <td style={{ padding: "10px 12px", color: "#4d6070" }}>{r.id}</td>
                    <td style={{ padding: "10px 12px", color: "#e6edf3" }}>{r.strat}</td>
                    <td style={{ padding: "10px 12px", color: "#4d6070", fontSize: 10 }}>{r.period}</td>
                    <td style={{ padding: "10px 12px", color: r.sharpe > 1.5 ? "#00ff9f" : "#f59e0b" }}>{r.sharpe > 0 ? r.sharpe.toFixed(2) : "—"}</td>
                    <td style={{ padding: "10px 12px", color: "#8b949e" }}>{r.sortino > 0 ? r.sortino.toFixed(2) : "—"}</td>
                    <td style={{ padding: "10px 12px", color: "#f43f5e" }}>{r.dd !== 0 ? `${r.dd}%` : "—"}</td>
                    <td style={{ padding: "10px 12px", color: r.ret > 0 ? "#00ff9f" : "#f43f5e" }}>{r.ret !== 0 ? `+${r.ret}%` : "—"}</td>
                    <td style={{ padding: "10px 12px", color: "#8b949e" }}>{r.fills > 0 ? r.fills.toLocaleString() : "—"}</td>
                    <td style={{ padding: "10px 12px" }}>
                      <span style={{
                        background: r.status === "complete" ? "#00ff9f15" : r.status === "running" ? "#60a5fa15" : "#1e2d3d",
                        color: r.status === "complete" ? "#00ff9f" : r.status === "running" ? "#60a5fa" : "#4d6070",
                        border: `1px solid ${r.status === "complete" ? "#00ff9f40" : r.status === "running" ? "#60a5fa40" : "#1e2d3d"}`,
                        borderRadius: 4, padding: "2px 8px", fontSize: 9, letterSpacing: "0.1em", textTransform: "uppercase"
                      }}>{r.status}</span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        {/* ─ Risk Tab ─ */}
        {activeTab === "risk" && (
          <div className="fade-in">
            <SectionTitle>Active Risk Rule Set — v2.4.1</SectionTitle>
            <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 16, marginBottom: 24 }}>
              {[
                { label: "Max Portfolio Drawdown", value: "10%", current: "5.2%", ok: true },
                { label: "Max Single Position (USD)", value: "$500,000", current: "$312,400", ok: true },
                { label: "Correlation Threshold", value: "0.75", current: "0.61", ok: true },
                { label: "Position Sizing Algorithm", value: "Vol-Target", current: "10% σ target", ok: true },
                { label: "Daily Loss Limit", value: "$150,000", current: "$42,100", ok: true },
                { label: "Max Leverage", value: "3×", current: "1.8×", ok: true },
              ].map(({ label, value, current, ok }) => (
                <div key={label} style={{ background: "#0d1117", border: "1px solid #1e2d3d", borderRadius: 8, padding: 18 }}>
                  <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 8 }}>
                    <span style={{ color: "#8b949e", fontSize: 11 }}>{label}</span>
                    <span style={{ color: ok ? "#00ff9f" : "#f43f5e", fontSize: 9 }}>● {ok ? "OK" : "BREACH"}</span>
                  </div>
                  <div style={{ display: "flex", justifyContent: "space-between" }}>
                    <span style={{ color: "#4d6070", fontSize: 11 }}>Limit: <span style={{ color: "#e6edf3" }}>{value}</span></span>
                    <span style={{ color: "#4d6070", fontSize: 11 }}>Current: <span style={{ color: ok ? "#00ff9f" : "#f43f5e" }}>{current}</span></span>
                  </div>
                </div>
              ))}
            </div>
            <div style={{ background: "#f59e0b08", border: "1px solid #f59e0b30", borderRadius: 8, padding: 16, display: "flex", alignItems: "center", gap: 12 }}>
              <span style={{ fontSize: 18 }}>⚠️</span>
              <span style={{ color: "#f59e0b", fontSize: 12 }}>Manual overrides require dual-approval electronic sign-off. Changes are audit-logged with immutable checksums.</span>
            </div>
          </div>
        )}
      </div>

      {/* Footer */}
      <div style={{ borderTop: "1px solid #1e2d3d", padding: "12px 32px", display: "flex", justifyContent: "space-between", color: "#4d6070", fontSize: 9, letterSpacing: "0.08em", background: "#0d1117" }}>
        <span>TradingKB © 2026 · SOC-2 Type II · MiFID II · Reg-NMS Compliant</span>
        <span>Uptime: 99.99% · Multi-region Active-Active · RPO: 0 · RTO: &lt;30s</span>
      </div>
    </div>
  );
}
