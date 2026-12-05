"use client";
import Link from "next/link";
import { useEffect, useState } from "react";
import GateChecks from "@/components/GateChecks";
import { api, num, usd } from "@/lib/api";

export default function Approvals() {
  const [tickets, setTickets] = useState<any[] | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [sizes, setSizes] = useState<Record<string, string>>({});
  const [result, setResult] = useState<Record<string, string>>({});

  async function load() {
    try {
      setTickets(await api("/approvals"));
      setErr(null);
    } catch (e: any) {
      setErr(e.message);
    }
  }
  useEffect(() => {
    load();
    const t = setInterval(load, 6000);
    return () => clearInterval(t);
  }, []);

  async function act(id: string, approve: boolean, asMarket = false) {
    try {
      const body: Record<string, unknown> = sizes[id] ? { size: Number(sizes[id]) } : {};
      if (asMarket) body.as_market = true;
      const r = approve ? await api(`/approvals/${id}/approve`, { method: "POST", json: body }) : await api(`/approvals/${id}/reject`, { method: "POST", json: {} });
      setResult((m) => ({ ...m, [id]: approve ? `Result: ${r.state}${r.reasons ? " — " + r.reasons.join("; ") : ""}` : "Rejected" }));
    } catch (e: any) {
      setResult((m) => ({ ...m, [id]: `Error: ${e.message}` }));
    }
    load();
  }

  if (err && !tickets) return <div className="state error" role="alert">Could not load approvals: {err}</div>;
  if (!tickets) return <div className="state">Loading approval tickets…</div>;
  if (tickets.length === 0) return (<>
    {Object.values(result).map((r, i) => <div key={i} className="panel" role="status">{r}</div>)}
    <div className="state">No orders are waiting for approval.</div></>);

  return (
    <>
      {tickets.map((t) => {
        const o = t.order, intent = t.decision?.intent;
        const stop = t.children.find((c: any) => c.order_type === "stop_market");
        const tp = t.children.find((c: any) => c.order_type === "take_profit_market");
        return (
          <section key={o.id} className="panel" aria-label={`Approval ticket ${o.symbol}`}>
            <h2>{o.side === "buy" ? "▲ BUY" : "▼ SELL"} {num(o.size, 6)} {o.symbol} · {o.order_type}{o.price ? ` @ ${num(o.price, 4)}` : ""} · {o.leverage}x · {o.network.toUpperCase()}</h2>
            <div className="grid2">
              <div>
                <h3>Intent</h3>
                {intent ? (
                  <table><tbody>
                    <tr><th>Notional</th><td className="num">{usd(intent.notional_usd)}</td></tr>
                    <tr><th>Stop-loss (on venue)</th><td className="num">{num(stop?.trigger_price, 4)}</td></tr>
                    <tr><th>Take-profit (on venue)</th><td className="num">{num(tp?.trigger_price, 4)}</td></tr>
                    <tr><th>Thesis</th><td>{intent.thesis}</td></tr>
                    <tr><th>Invalidation</th><td>{intent.invalidation}</td></tr>
                    <tr><th>PM reason</th><td>{t.decision.pm_reason}</td></tr>
                  </tbody></table>
                ) : <div className="muted">Manual order (no agent intent).</div>}
                <h3>Evidence</h3>
                {intent ? <pre>{JSON.stringify({ mark: intent.mark_at_intent, mark_ts: intent.mark_ts, atr: intent.atr, rows: intent.evidence }, null, 1)}</pre> : null}
                {t.decision && <Link href={`/runs/${t.decision.run_id}`}>See the full run →</Link>}
              </div>
              <div>
                <h3>Risk gate (fresh check) · {t.gate.passed ? <span className="pos">✔ WOULD PASS</span> : <span className="neg">✘ WOULD FAIL</span>}</h3>
                <GateChecks checks={t.gate.checks} />
              </div>
            </div>
            <div className="row" style={{ marginTop: 10 }}>
              <label>Edit size (≤ {num(o.size, 6)}): <input inputMode="decimal" value={sizes[o.id] ?? ""} placeholder={String(o.size)}
                onChange={(e) => setSizes((s) => ({ ...s, [o.id]: e.target.value }))} style={{ width: 120 }} /></label>
              <button className="primary" onClick={() => act(o.id, true)}>Approve{sizes[o.id] ? " edited size" : ""}</button>
              {o.order_type === "limit" && <button onClick={() => act(o.id, true, true)}
                title="Fill now at the current price instead of waiting for the limit (still risk-gated)">Approve at market</button>}
              <button className="danger" onClick={() => act(o.id, false)}>Reject</button>
              {result[o.id] && <span role="status">{result[o.id]}</span>}
            </div>
          </section>
        );
      })}
    </>
  );
}
