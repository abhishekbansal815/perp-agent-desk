"use client";
import { useState } from "react";
import { api } from "@/lib/api";

export default function Login() {
  const [username, setU] = useState("trader");
  const [password, setP] = useState("");
  const [err, setErr] = useState<string | null>(null);
  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setErr(null);
    try {
      await api("/login", { method: "POST", json: { username, password } });
      location.href = "/";
    } catch (e: any) {
      setErr(e.message);
    }
  }
  return (
    <main style={{ display: "grid", placeItems: "center", minHeight: "100vh" }}>
      <form className="panel" onSubmit={submit} style={{ width: 320, display: "grid", gap: 10 }}>
        <h2>Perp Desk · sign in</h2>
        <label>Username<input value={username} onChange={(e) => setU(e.target.value)} autoComplete="username" style={{ width: "100%" }} /></label>
        <label>Password<input type="password" value={password} onChange={(e) => setP(e.target.value)} autoComplete="current-password" style={{ width: "100%" }} /></label>
        {err && <div className="state error" role="alert">{err}</div>}
        <button className="primary">Sign in</button>
      </form>
    </main>
  );
}
