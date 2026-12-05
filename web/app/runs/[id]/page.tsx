"use client";
import Link from "next/link";
import { use, useEffect, useState } from "react";
import { api, num, usd } from "@/lib/api";
import GateChecks from "@/components/GateChecks";

type Ev = { id: number; stage: string; agent: string | null; kind: string; payload: any; ts: string };
const STAGES = [
  { key: "data", label: "Market data + chop score" },
  { key: "analysts", label: "Analysts (parallel)" },
  { key: "debate", label: "Bull vs Bear → Research Manager" },
  { key: "trader", label: "Trader → OrderIntent" },
  { key: "risk", label: "Risk debate" },
  { key: "pm", label: "Portfolio Manager" },
  { key: "decision", label: "Decision" },
];

export default function RunView({ params }: { params: Promise<{ id: string }> }) {
  const { id } = use(params);
  const [events, setEvents] = useState<Ev[]>([]);
  const [detail, setDetail] = useState<any>(null);
  const [conn, setConn] = useState<"connecting" | "live" | "closed" | "error">("connecting");

  useEffect(() => {
    const es = new EventSource(`/api/runs/${id}/stream`);
    es.addEventListener("open", () => setConn("live"));
    es.addEventListener("run", (m) => {
      const e = JSON.parse((m as MessageEvent).data) as Ev;
      setEvents((prev) => (prev.some((p) => p.id === e.id) ? prev : [...prev, e].sort((a, b) => a.id - b.id)));
      if (e.stage === "run" && e.kind === "status" && e.payload.state !== "running") {
        setConn("closed");
        es.close();
        api(`/runs/${id}`).then(setDetail).catch(() => {});
      }
    });
    es.onerror = () => { setConn((c) => (c === "closed" ? c : "error")); };
    // Also load the saved events, so a finished run renders even if the stream is slow or blocked by a proxy.
    api(`/runs/${id}`).then((d) => {
      setDetail(d);
      setEvents((prev) => {
        const seen = new Set(prev.map((p) => p.id));
        return [...prev, ...(d.events ?? []).filter((e: Ev) => !seen.has(e.id))].sort((a, b) => a.id - b.id);
      });
      if (d.run && d.run.status !== "running") { setConn("closed"); es.close(); }
    }).catch(() => {});
    return () => es.close();
  }, [id]);

  const by = (stage: string) => events.filter((e) => e.stage === stage);
  const final = events.find((e) => e.stage === "run" && e.kind === "status" && e.payload.state !== "running");
  const err = events.find((e) => e.kind === "error");
  const entry = detail?.orders?.find((o: any) => !o.parent_id);

  return (
    <>
      <section className="panel">
        <div className="row">
          <h2 style={{ margin: 0 }}>Run {id.slice(0, 8)} {detail?.run ? `· ${detail.run.symbol} · ${detail.run.network} · ${detail.run.model_profile}` : ""}</h2>
          <span className="spacer" />
          <span className={`badge ${conn === "error" ? "stale" : ""}`} role="status">
            {conn === "live" ? "● streaming" : conn === "closed" ? "finished" : conn === "error" ? "⚠ stream disconnected (retrying)" : "connecting…"}
          </span>
        </div>
        {final && <p>Status: <strong>{final.payload.state}</strong> · outcome: <strong>{final.payload.outcome ?? "—"}</strong> · tokens {num(final.payload.tokens, 0)} · cost {usd(final.payload.cost_usd, 4)}</p>}
        {!final && detail?.run && detail.run.status !== "running" && <p>Status: <strong>{detail.run.status}</strong></p>}
        {err ? <div className="state error" role="alert">{err.payload.error}</div>
          : detail?.run?.error && <div className="state error" role="alert">{detail.run.error}</div>}
      </section>

      <section className="panel">
        <h2>Pipeline</h2>
        {STAGES.filter((s) => s.key !== "decision" || by("decision").length > 0).map((s) => {
          const evs = by(s.key);
          const state = evs.length === 0 ? "" : evs.some((e) => e.kind === "status" && e.payload.state === "running") && evs.length < 2 ? "running" : "done";
          return (
            <div key={s.key} className={`stage ${state}`}>
              <strong>{s.label}</strong> <span className="muted">{evs.length === 0 ? (final ? "skipped" : "waiting") : ""}</span>
              {evs.map((e) => <EventView key={e.id} e={e} />)}
            </div>
          );
        })}
      </section>

      {detail?.decision && (
        <section className="panel">
          <h2>Gate verdict & execution</h2>
          {entry ? (
            <>
              <p>Entry order: <strong>{entry.side} {num(entry.size, 6)} {entry.symbol}</strong> · state <strong>{entry.state}</strong> · approval {entry.approval}
                {entry.approval === "pending" && <> · <Link href="/approvals">open approval ticket →</Link></>}</p>
              {entry.gate_checks && <GateChecks checks={entry.gate_checks.checks} />}
            </>
          ) : <div className="state">No order was created ({detail.decision.action}).</div>}
        </section>
      )}
    </>
  );
}

function EventView({ e }: { e: Ev }) {
  const p = e.payload;
  if (e.kind === "report") return <div><em>{e.agent}</em>: <strong>{p.report.stance}</strong> ({Math.round(p.report.confidence * 100)}%) — {p.report.key_points.join(" · ")}{p.attempts > 1 && <span className="warn"> (repaired after {p.attempts - 1} bad reply)</span>}</div>;
  if (e.kind === "debate" && e.stage === "debate") return <div><em>{p.side} r{p.round}</em> ({Math.round(p.conviction * 100)}%{p.concede ? ", concedes" : ""}): {p.argument}</div>;
  if (e.kind === "debate" && e.stage === "risk") return <div><em>{p.voice}</em>: <strong>{p.recommendation}</strong>{p.recommendation === "resize" ? ` ×${p.size_multiplier}` : ""} — {p.reason}</div>;
  if (e.kind === "verdict" && e.agent === "research_manager") return <div>Verdict: <strong>{p.stance.toUpperCase()}</strong> ({Math.round(p.conviction * 100)}%) {p.no_trade_reason !== "none" ? `· reason: ${p.no_trade_reason}` : ""} — {p.reasoning}</div>;
  if (e.kind === "verdict") return <div>Decision: <strong>{(p.action ?? "").toUpperCase()}</strong>{p.size_multiplier && p.action === "resize" ? ` ×${p.size_multiplier}` : ""} — {p.reason}</div>;
  if (e.kind === "intent" && p.trade === false) return <div>Trader declined: {p.thesis}</div>;
  if (e.kind === "intent")
    return (
      <table>
        <tbody>
          <tr><th>Side</th><td>{p.side === "long" ? "▲ LONG" : "▼ SHORT"} {p.symbol}</td><th>Notional</th><td className="num">{usd(p.notional_usd)}</td></tr>
          <tr><th>Type</th><td>{p.order_type} {p.time_in_force}</td><th>Limit</th><td className="num">{num(p.limit_price, 4)}</td></tr>
          <tr><th>Stop-loss</th><td className="num">{num(p.stop_loss, 4)}</td><th>Take-profit</th><td className="num">{num(p.take_profit, 4)}</td></tr>
          <tr><th>Leverage</th><td className="num">{p.leverage}x</td><th>Mark / ATR</th><td className="num">{num(p.mark_at_intent, 4)} / {num(p.atr, 4)}</td></tr>
          <tr><th>Thesis</th><td colSpan={3}>{p.thesis}</td></tr>
          <tr><th>Invalidation</th><td colSpan={3}>{p.invalidation}</td></tr>
          <tr><th>Evidence</th><td colSpan={3}><code>{JSON.stringify(p.evidence?.mark)}</code> (mark row {p.mark_ts})</td></tr>
        </tbody>
      </table>
    );
  if (e.kind === "status" && e.stage === "data" && p.state === "ready")
    return <div>Mark {num(p.mark?.mark, 4)} (age {Math.round(p.mark_age_s)}s{p.mark_age_s > 120 ? <span className="warn"> STALE</span> : null}) · chop score <strong>{p.chop_score?.score}</strong> ({p.chop_score?.band}){!p.chop_score?.oi_available && <span className="warn"> · OI history missing</span>}</div>;
  if (e.kind === "status") return null;
  return <pre>{JSON.stringify(p, null, 1)}</pre>;
}
