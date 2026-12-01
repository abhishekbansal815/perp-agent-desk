"use client";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useState } from "react";
import { api } from "@/lib/api";
import { useDeskState } from "./useDeskState";
import Chat from "./Chat";

const NAV = [
  { href: "/", label: "Runs" },
  { href: "/desk", label: "Desk" },
  { href: "/approvals", label: "Approvals" },
  { href: "/history", label: "History" },
  { href: "/admin", label: "Admin" },
];

export default function Shell({ children }: { children: React.ReactNode }) {
  const path = usePathname();
  const { state, connected, refresh } = useDeskState();
  const [confirmKill, setConfirmKill] = useState(false);
  const [flatten, setFlatten] = useState(false);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  if (path.startsWith("/login")) return <>{children}</>;

  const net = state?.desk.network ?? "…";
  const stale = state?.feeds.filter((f) => f.stale) ?? [];

  async function doKill() {
    setBusy(true);
    try {
      const r = await api("/kill", { method: "POST", json: { flatten } });
      setMsg(`Kill switch ON: ${r.local_cancelled} orders cancelled${flatten ? ", positions flattened" : ""}.`);
    } catch (e: any) {
      setMsg(`Kill failed: ${e.message}`);
    } finally {
      setBusy(false);
      setConfirmKill(false);
      refresh();
    }
  }
  async function doRearm() {
    setBusy(true);
    try {
      await api("/rearm", { method: "POST" });
      setMsg("Desk re-armed.");
    } finally {
      setBusy(false);
      refresh();
    }
  }

  return (
    <div className="shell">
      {state?.desk.is_mainnet ? (
        <div className="mainnet-banner" role="alert">
          ⚠ MAINNET · REAL MONEY · {state.desk.trading_unlocked ? "TRADING UNLOCKED (approval mode)" : "TRADING LOCKED"}
        </div>
      ) : <div />}
      <header className="top">
        <span className="brand">Perp Desk</span>
        <nav aria-label="Main">
          {NAV.map((n) => (
            <Link key={n.href} href={n.href} className={path === n.href ? "active" : ""}>
              {n.label}
              {n.href === "/approvals" && state?.pending_approvals ? ` (${state.pending_approvals})` : ""}
            </Link>
          ))}
        </nav>
        <span className="spacer" />
        {!connected && <span className="badge stale" role="status">⚠ API disconnected</span>}
        <span className={`badge ${net}`} title="Active network (operator switches it on the Admin page)">NETWORK: {net.toUpperCase()}</span>
        <span className="badge" title="Active model profile">MODEL: {state?.model_profile.name ?? "…"} ({state?.model_profile.tier ?? "…"})</span>
        <span className="badge" title="Order mode">MODE: {state?.desk.mode ?? "…"}</span>
        {stale.length > 0 && (
          <span className="badge stale" title={stale.map((f) => `${f.feed}: ${f.last_error ?? "no data"}`).join("\n")}>
            ⚠ STALE: {stale.map((f) => f.feed).join(", ")}
          </span>
        )}
        {state?.desk.killed ? (
          <>
            <span className="badge killed" role="status">■ KILLED</span>
            <button onClick={doRearm} disabled={busy}>Re-arm</button>
          </>
        ) : confirmKill ? (
          <span className="row" role="group" aria-label="Confirm kill switch">
            <label><input type="checkbox" checked={flatten} onChange={(e) => setFlatten(e.target.checked)} /> also flatten positions</label>
            <button className="danger" onClick={doKill} disabled={busy}>Confirm KILL</button>
            <button onClick={() => setConfirmKill(false)}>Cancel</button>
          </span>
        ) : (
          <button className="danger" onClick={() => setConfirmKill(true)} aria-label="Kill switch">■ KILL SWITCH</button>
        )}
      </header>
      <div className="with-chat">
        <main className="content">
          {msg && <div className="panel" role="status">{msg} <button onClick={() => setMsg(null)}>dismiss</button></div>}
          {children}
        </main>
        <Chat network={net} />
      </div>
    </div>
  );
}
