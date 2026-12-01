"use client";
import { useState } from "react";
import { api } from "@/lib/api";
import { useDeskState } from "@/components/useDeskState";

// Operator screen. Every action here needs the operator token (kept only in this page's memory, never stored).
// The chat copilot has no tool for any of these.
export default function Admin() {
  const { state, refresh } = useDeskState();
  const [token, setToken] = useState("");
  const [phrase, setPhrase] = useState("");
  const [msg, setMsg] = useState<string | null>(null);

  async function call(path: string, json: unknown) {
    try {
      const r = await api(path, { method: "POST", json, operatorToken: token });
      setMsg(`OK: ${JSON.stringify(r)}`);
    } catch (e: any) {
      setMsg(`Refused: ${e.message}`);
    }
    refresh();
  }
  async function setMode(mode: string) {
    try {
      await api("/mode", { method: "POST", json: { mode } });
      setMsg(`Mode set to ${mode}`);
    } catch (e: any) {
      setMsg(`Refused: ${e.message}`);
    }
    refresh();
  }

  return (
    <>
      <section className="panel">
        <h2>Operator token</h2>
        <label>Token <input type="password" value={token} onChange={(e) => setToken(e.target.value)} autoComplete="off" style={{ width: 320 }} /></label>
        <p className="muted">Required for network switch, mainnet unlock and model profile. Not saved anywhere.</p>
        {msg && <div className={msg.startsWith("OK") ? "state" : "state error"} role="status">{msg}</div>}
      </section>
      <section className="grid2">
        <div className="panel">
          <h2>Network (whole desk)</h2>
          <p>Active: <strong>{state?.desk.network.toUpperCase()}</strong> · trading {state?.desk.trading_unlocked ? "unlocked" : "LOCKED"}</p>
          <div className="row">
            {["paper", "testnet", "mainnet"].map((n) => (
              <button key={n} className={n === "mainnet" ? "danger" : ""} disabled={!token || state?.desk.network === n}
                onClick={() => call("/admin/network", { network: n })}>Switch to {n}</button>
            ))}
          </div>
          <p className="muted">Switching to mainnet always arrives LOCKED and in approval mode, with mainnet&apos;s own tighter limits.</p>
        </div>
        <div className="panel">
          <h2>Mainnet lock</h2>
          <label>Type <code>I UNDERSTAND THIS IS REAL MONEY</code><input value={phrase} onChange={(e) => setPhrase(e.target.value)} style={{ width: "100%" }} /></label>
          <div className="row" style={{ marginTop: 8 }}>
            <button className="danger" disabled={!token || !phrase} onClick={() => call("/admin/unlock-mainnet", { confirm: phrase })}>Unlock mainnet</button>
            <button disabled={!token} onClick={() => call("/admin/lock-mainnet", {})}>Lock mainnet</button>
          </div>
        </div>
        <div className="panel">
          <h2>Model profile</h2>
          <p>Active: <strong>{state?.model_profile.name}</strong> ({state?.model_profile.default_model})</p>
          <div className="row">
            {["free", "free_local", "paid", "scripted"].map((p) => (
              <button key={p} disabled={!token || state?.model_profile.name === p} onClick={() => call("/admin/model-profile", { profile: p })}>{p}</button>
            ))}
          </div>
        </div>
        <div className="panel">
          <h2>Order mode</h2>
          <p>Current: <strong>{state?.desk.mode}</strong></p>
          <div className="row"><button onClick={() => setMode("approval")}>Approval (default)</button><button onClick={() => setMode("auto")}>Auto</button></div>
          <p className="muted">Mainnet is pinned to approval mode.</p>
        </div>
        <div className="panel">
          <h2>Active limits</h2>
          <pre>{JSON.stringify(state?.desk.limits, null, 1)}</pre>
        </div>
      </section>
    </>
  );
}
