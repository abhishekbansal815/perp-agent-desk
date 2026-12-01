"use client";
import Link from "next/link";
import { useEffect, useState } from "react";
import { api, num, pnlClass, signed, time, usd } from "@/lib/api";

const TABS = ["runs", "decisions", "orders", "fills", "audit", "latency"] as const;

export default function History() {
  const [h, setH] = useState<any>(null);
  const [fills, setFills] = useState<any[]>([]);
  const [err, setErr] = useState<string | null>(null);
  const [tab, setTab] = useState<(typeof TABS)[number]>("runs");
  const [hours, setHours] = useState(24);

  useEffect(() => {
    api("/history").then(setH).catch((e) => setErr(e.message));
  }, []);
  useEffect(() => {
    api(`/fills?hours=${hours}`).then(setFills).catch(() => {});
  }, [hours]);

  if (err) return <div className="state error" role="alert">Could not load history: {err}</div>;
  if (!h) return <div className="state">Loading history…</div>;
  const maxBucket = Math.max(1, ...h.latency.histogram.map((b: any) => b.count));
  return (
    <>
      <section className="panel">
        <div className="row" role="tablist">
          {TABS.map((t) => <button key={t} role="tab" aria-selected={tab === t} className={tab === t ? "primary" : ""} onClick={() => setTab(t)}>{t}</button>)}
          <span className="spacer" />
          <span className="muted">Network {h.network.toUpperCase()} · total LLM spend {usd(h.llm_spend_usd, 4)}</span>
        </div>
      </section>

      {tab === "runs" && <Table rows={h.runs} empty="No runs." cols={[
        ["Started", (r) => <Link href={`/runs/${r.id}`}>{time(r.started_at)}</Link>], ["Symbol", (r) => r.symbol], ["Model", (r) => r.model_profile],
        ["Status", (r) => r.status], ["Outcome", (r) => r.outcome ?? "—"], ["Tokens", (r) => num(r.tokens, 0), true], ["Cost", (r) => usd(r.cost_usd, 4), true]]} />}

      {tab === "decisions" && <Table rows={h.decisions} empty="No decisions." cols={[
        ["Time", (r) => <Link href={`/runs/${r.run_id}`}>{time(r.created_at)}</Link>], ["Symbol", (r) => r.symbol], ["Action", (r) => r.action],
        ["Side", (r) => (r.side === "long" ? "▲ long" : r.side === "short" ? "▼ short" : "—")], ["Notional", (r) => usd(r.notional ? Number(r.notional) : null), true],
        ["Net PnL (24h)", (r) => <span className={pnlClass(r.net_pnl_usd)}>{r.net_pnl_usd === null ? "pending" : signed(r.net_pnl_usd)}</span>, true],
        ["Fees", (r) => usd(r.fees_usd, 4), true], ["Funding", (r) => signed(r.funding_usd, 4), true], ["PM reason", (r) => r.pm_reason]]} />}

      {tab === "orders" && <Table rows={h.orders} empty="No orders." cols={[
        ["Time", (r) => time(r.created_at)], ["Client id", (r) => r.client_order_id, true], ["Symbol", (r) => r.symbol], ["Side", (r) => r.side.toUpperCase()],
        ["Type", (r) => r.order_type], ["Size", (r) => num(r.size, 6), true], ["Price", (r) => num(r.price ?? r.trigger_price, 4), true], ["State", (r) => r.state],
        ["Latency", (r) => (r.latency_ms === null ? "—" : `${r.latency_ms} ms`), true], ["Actor", (r) => r.actor], ["Reject reason", (r) => r.reject_reason ?? ""]]} />}

      {tab === "fills" && (
        <section className="panel">
          <div className="row"><label>Window <select value={hours} onChange={(e) => setHours(Number(e.target.value))}>
            <option value={12}>last 12h</option><option value={24}>last 24h (last night)</option><option value={72}>last 3 days</option><option value={720}>last 30 days</option>
          </select></label></div>
          <Table rows={fills} empty="No fills in this window." bare cols={[
            ["Time", (r) => time(r.ts)], ["Symbol", (r) => r.symbol], ["Side", (r) => r.side.toUpperCase()], ["Price", (r) => num(r.price, 4), true],
            ["Size", (r) => num(r.size, 6), true], ["Fee", (r) => usd(r.fee_usd, 4), true], ["Realised", (r) => <span className={pnlClass(r.realized_pnl)}>{signed(r.realized_pnl)}</span>, true]]} />
        </section>
      )}

      {tab === "audit" && <Table rows={h.audit} empty="Audit log is empty." cols={[
        ["#", (r) => r.id, true], ["Time", (r) => time(r.ts)], ["Actor", (r) => r.actor], ["Event", (r) => <span className={r.event === "gate_reject" ? "neg" : ""}>{r.event}</span>],
        ["Detail", (r) => <details><summary>{(r.detail.checks ? r.detail.checks.filter((c: any) => !c.passed).map((c: any) => c.name).join(", ") : "") || "view"}</summary><pre>{JSON.stringify(r.detail, null, 1)}</pre></details>]]} />}

      {tab === "latency" && (
        <section className="panel">
          <h2>Order latency (last market-data message used by the gate → venue acknowledgement)</h2>
          <p className="tabular" style={{ textAlign: "left" }}>p50 <strong>{h.latency.p50_ms ?? "—"} ms</strong> · p95 <strong>{h.latency.p95_ms ?? "—"} ms</strong> · n = {h.latency.n}</p>
          {h.latency.n === 0 ? <div className="state">No acknowledged orders yet.</div> : (
            <div className="histbar" role="img" aria-label="Latency histogram">
              {h.latency.histogram.map((b: any) => (
                <div key={b.le} style={{ height: `${(b.count / maxBucket) * 100}%` }} title={`≤ ${b.le} ms: ${b.count}`}>
                  <span>≤{b.le >= 1e9 ? "∞" : b.le}</span>
                </div>
              ))}
            </div>
          )}
        </section>
      )}
    </>
  );
}

function Table({ rows, cols, empty, bare }: { rows: any[]; cols: [string, (r: any) => React.ReactNode, boolean?][]; empty: string; bare?: boolean }) {
  const body = rows.length === 0 ? <div className="state">{empty}</div> : (
    <div style={{ overflow: "auto", maxHeight: "70vh" }}>
      <table>
        <thead><tr>{cols.map(([h, , n]) => <th key={h} className={n ? "num" : ""}>{h}</th>)}</tr></thead>
        <tbody>{rows.map((r, i) => <tr key={r.id ?? i}>{cols.map(([h, f, n]) => <td key={h} className={n ? "num" : ""}>{f(r)}</td>)}</tr>)}</tbody>
      </table>
    </div>
  );
  return bare ? body : <section className="panel">{body}</section>;
}
