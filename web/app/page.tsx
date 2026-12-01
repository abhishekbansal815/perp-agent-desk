"use client";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { api, time, usd } from "@/lib/api";

type Run = { id: string; symbol: string; network: string; model_profile: string; status: string; outcome: string | null;
  action: string | null; chop_score: number | null; cost_usd: number; tokens_in: number; tokens_out: number; started_at: string };

export default function Runs() {
  const router = useRouter();
  const [runs, setRuns] = useState<Run[] | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [symbol, setSymbol] = useState("BTC");
  const [profile, setProfile] = useState("");
  const [starting, setStarting] = useState(false);

  async function load() {
    try {
      setRuns(await api<Run[]>("/runs"));
      setErr(null);
    } catch (e: any) {
      setErr(e.message);
    }
  }
  useEffect(() => {
    load();
    const t = setInterval(load, 5000);
    return () => clearInterval(t);
  }, []);

  async function start() {
    setStarting(true);
    try {
      const r = await api<{ run_id: string }>("/runs", { method: "POST", json: { symbol, model_profile: profile || null } });
      router.push(`/runs/${r.run_id}`);
    } catch (e: any) {
      setErr(e.message);
      setStarting(false);
    }
  }

  return (
    <>
      <section className="panel">
        <h2>Start an analysis run</h2>
        <div className="row">
          <label>Symbol <select value={symbol} onChange={(e) => setSymbol(e.target.value)}>{["BTC", "ETH", "SOL"].map((s) => <option key={s}>{s}</option>)}</select></label>
          <label>Model <select value={profile} onChange={(e) => setProfile(e.target.value)}>
            <option value="">active profile</option><option value="free">free (Groq)</option><option value="free_local">free_local (Ollama)</option>
            <option value="paid">paid</option><option value="scripted">scripted (offline demo)</option></select></label>
          <button className="primary" onClick={start} disabled={starting}>{starting ? "Starting…" : "Run analysis"}</button>
          <span className="muted">The run streams live. Orders it proposes go to Approvals (approval mode) and always through the risk gate.</span>
        </div>
      </section>
      <section className="panel">
        <h2>Recent runs</h2>
        {err && <div className="state error" role="alert">Could not load runs: {err}</div>}
        {!runs && !err && <div className="state">Loading…</div>}
        {runs && runs.length === 0 && <div className="state">No runs yet. Start one above.</div>}
        {runs && runs.length > 0 && (
          <table>
            <thead><tr><th>Started</th><th>Symbol</th><th>Network</th><th>Model</th><th>Status</th><th>Decision</th><th className="num">Chop</th><th className="num">Tokens</th><th className="num">Cost</th></tr></thead>
            <tbody>
              {runs.map((r) => (
                <tr key={r.id}>
                  <td><Link href={`/runs/${r.id}`}>{time(r.started_at)}</Link></td>
                  <td>{r.symbol}</td><td>{r.network}</td><td>{r.model_profile}</td>
                  <td className={r.status === "completed" ? "" : r.status === "running" ? "warn" : "neg"}>{r.status}</td>
                  <td>{r.action ?? r.outcome ?? "—"}</td>
                  <td className="num">{r.chop_score ?? "—"}</td>
                  <td className="num">{(r.tokens_in + r.tokens_out).toLocaleString()}</td>
                  <td className="num">{usd(r.cost_usd, 4)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
    </>
  );
}
