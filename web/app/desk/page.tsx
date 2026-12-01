"use client";
import { useEffect, useState } from "react";
import { api, ago, num, pnlClass, signed, time, usd } from "@/lib/api";

export default function Desk() {
  const [d, setD] = useState<any>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);

  async function load() {
    try {
      setD(await api("/desk"));
      setErr(null);
    } catch (e: any) {
      setErr(e.message);
    }
  }
  useEffect(() => {
    load();
    const t = setInterval(load, 4000);
    return () => clearInterval(t);
  }, []);

  async function reduce(symbol: string, fraction: number) {
    setBusy(symbol);
    try {
      const r = await api("/reduce", { method: "POST", json: { symbol, fraction } });
      setNote(`${symbol}: ${r.state}${r.reasons ? " — " + r.reasons.join("; ") : ""}`);
    } catch (e: any) {
      setNote(e.message);
    } finally {
      setBusy(null);
      load();
    }
  }

  if (err && !d) return <div className="state error" role="alert">Could not load desk: {err}</div>;
  if (!d) return <div className="state">Loading desk…</div>;
  const acct = d.account ?? {};
  return (
    <>
      {err && <div className="state error" role="alert">Connection problem, showing last data: {err}</div>}
      {note && <div className="panel" role="status">{note} <button onClick={() => setNote(null)}>dismiss</button></div>}
      {d.reconciliation && !d.reconciliation.ok && (
        <div className="panel" role="alert" style={{ borderColor: "var(--warn)" }}>
          <strong className="warn">⚠ Last reconciliation found differences ({time(d.reconciliation.ts)})</strong>
          <pre>{JSON.stringify(d.reconciliation.diffs, null, 1)}</pre>
        </div>
      )}
      <section className="grid2">
        <div className="panel">
          <h2>Account · {d.network.toUpperCase()}</h2>
          {acct.error ? <div className="state error">{acct.error}</div> : (
            <table><tbody>
              <tr><th>Equity</th><td className="num">{usd(acct.equity_usd)}</td></tr>
              {"unrealized_pnl_usd" in acct && <tr><th>Unrealised PnL</th><td className={`num ${pnlClass(acct.unrealized_pnl_usd)}`}>{signed(acct.unrealized_pnl_usd)}</td></tr>}
              {"available_usd" in acct && <tr><th>Available</th><td className="num">{usd(acct.available_usd)}</td></tr>}
              <tr><th>Account</th><td className="num">{acct.address ?? acct.account_index ?? "—"}</td></tr>
            </tbody></table>
          )}
        </div>
      </section>
      <section className="panel">
        <h2>Positions</h2>
        {d.positions.length === 0 ? <div className="state">No open positions.</div> : (
          <table>
            <thead><tr><th>Symbol</th><th>Side</th><th className="num">Size</th><th className="num">Entry</th><th className="num">Mark</th><th className="num">Liq. price</th><th className="num">Unrealised PnL</th><th className="num">Funding paid</th><th></th></tr></thead>
            <tbody>{d.positions.map((p: any) => (
              <tr key={p.symbol}>
                <td>{p.symbol}</td><td>{p.side === "long" ? "▲ LONG" : "▼ SHORT"}</td>
                <td className="num">{num(Math.abs(p.size), 6)}</td><td className="num">{num(p.entry, 4)}</td>
                <td className="num">{num(p.mark, 4)} <span className="muted">{p.mark_ts ? ago(p.mark_ts) : ""}</span></td>
                <td className="num">{num(p.liquidation_price, 4)}</td>
                <td className={`num ${pnlClass(p.unrealized_pnl)}`}>{signed(p.unrealized_pnl)}</td>
                <td className="num">{usd(p.funding_paid, 4)}</td>
                <td><div className="row">
                  <button onClick={() => reduce(p.symbol, 0.5)} disabled={busy === p.symbol}>Cut 50%</button>
                  <button onClick={() => reduce(p.symbol, 1)} disabled={busy === p.symbol}>Close</button>
                </div></td>
              </tr>))}
            </tbody>
          </table>
        )}
      </section>
      <section className="panel">
        <h2>Open orders</h2>
        {d.open_orders.length === 0 ? <div className="state">No open orders.</div> : (
          <table>
            <thead><tr><th>Created</th><th>Symbol</th><th>Side</th><th>Type</th><th className="num">Size</th><th className="num">Price</th><th className="num">Trigger</th><th>Reduce-only</th><th>State</th></tr></thead>
            <tbody>{d.open_orders.map((o: any) => (
              <tr key={o.id}><td>{time(o.created_at)}</td><td>{o.symbol}</td><td>{o.side.toUpperCase()}</td><td>{o.order_type}</td>
                <td className="num">{num(o.size, 6)}</td><td className="num">{num(o.price, 4)}</td><td className="num">{num(o.trigger_price, 4)}</td>
                <td>{o.reduce_only ? "yes" : "no"}</td><td>{o.state}</td></tr>))}
            </tbody>
          </table>
        )}
      </section>
      <section className="panel">
        <h2>Fills</h2>
        {d.fills.length === 0 ? <div className="state">No fills yet.</div> : (
          <table>
            <thead><tr><th>Time</th><th>Symbol</th><th>Side</th><th className="num">Price</th><th className="num">Size</th><th className="num">Fee</th><th className="num">Realised PnL</th></tr></thead>
            <tbody>{d.fills.map((f: any) => (
              <tr key={f.id}><td>{time(f.ts)}</td><td>{f.symbol}</td><td>{f.side.toUpperCase()}</td><td className="num">{num(f.price, 4)}</td>
                <td className="num">{num(f.size, 6)}</td><td className="num">{usd(f.fee_usd, 4)}</td>
                <td className={`num ${pnlClass(f.realized_pnl)}`}>{signed(f.realized_pnl)}</td></tr>))}
            </tbody>
          </table>
        )}
      </section>
    </>
  );
}
