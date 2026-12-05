"use client";
import { useRef, useState } from "react";
import { api, postStream } from "@/lib/api";

type Msg =
  | { kind: "user" | "assistant"; text: string; sources?: string[] }
  | { kind: "tool"; text: string }
  | { kind: "card"; id: string; action: string; params: any; network: string; status: "pending" | "done" | "cancelled" | "error"; result?: string };

function sourceLink(s: string) {
  const [type, id] = s.split(":");
  if (type === "run") return <a key={s} href={`/runs/${id}`}>{s.slice(0, 16)}…</a>;
  if (type === "order" || type === "fill") return <a key={s} href="/history">{s.slice(0, 16)}…</a>;
  return <span key={s} className="muted">{s.slice(0, 32)}</span>;
}

export default function Chat({ network }: { network: string }) {
  const [log, setLog] = useState<Msg[]>([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const endRef = useRef<HTMLDivElement>(null);
  const scroll = () => setTimeout(() => endRef.current?.scrollIntoView({ behavior: "smooth" }), 20);

  async function send() {
    const text = input.trim();
    if (!text || busy) return;
    setInput("");
    setBusy(true);
    const history = log.filter((m) => m.kind === "user" || m.kind === "assistant").map((m: any) => ({ role: m.kind, content: m.text }));
    setLog((l) => [...l, { kind: "user", text }, { kind: "assistant", text: "" }]);
    scroll();
    try {
      await postStream("/chat", { message: text, history }, (event, data) => {
        setLog((l) => {
          const out = [...l];
          const lastAssistant = () => {
            for (let i = out.length - 1; i >= 0; i--) if (out[i].kind === "assistant") return i;
            return -1;
          };
          if (event === "tool_call") out.splice(lastAssistant(), 0, { kind: "tool", text: `🔧 ${data.tool}(${JSON.stringify(data.args)})` });
          if (event === "confirm_card") out.splice(lastAssistant(), 0, { kind: "card", id: data.id, action: data.kind, params: data.params, network: data.network, status: "pending" });
          if (event === "token") {
            const i = lastAssistant();
            out[i] = { ...(out[i] as any), text: (out[i] as any).text + data.text };
          }
          if (event === "answer") {
            const i = lastAssistant();
            out[i] = { kind: "assistant", text: data.text, sources: data.sources };
          }
          if (event === "error") {
            const i = lastAssistant();
            out[i] = { kind: "assistant", text: `⚠ ${data.text}` };
          }
          return out;
        });
        scroll();
      });
    } catch (e: any) {
      setLog((l) => [...l.slice(0, -1), { kind: "assistant", text: `⚠ Chat unavailable (${e.message}). The kill switch in the header still works.` }]);
    } finally {
      setBusy(false);
    }
  }

  async function decide(i: number, confirm: boolean) {
    const card = log[i] as Extract<Msg, { kind: "card" }>;
    try {
      const r = await api(`/actions/${card.id}/${confirm ? "confirm" : "cancel"}`, { method: "POST" });
      setLog((l) => l.map((m, j) => (j === i ? { ...card, status: confirm ? "done" : "cancelled", result: confirm ? JSON.stringify(r.result) : undefined } : m)));
    } catch (e: any) {
      setLog((l) => l.map((m, j) => (j === i ? { ...card, status: "error", result: e.message } : m)));
    }
  }

  return (
    <aside className="chat" aria-label="Chat copilot">
      <div className="panel" style={{ borderRadius: 0, border: 0, borderBottom: "1px solid var(--line)" }}>
        <strong>Copilot</strong> <span className="muted">· answers only from desk data · actions need a confirm click</span>
      </div>
      <div className="chat-log" aria-live="polite">
        {log.length === 0 && (
          <div className="state">
            Try: “Why did we go long ETH yesterday?” · “What is my exposure and what has funding cost me?” · “Run an analysis on SOL” · “Kill everything.”
          </div>
        )}
        {log.map((m, i) =>
          m.kind === "card" ? (
            <div key={i} className="card" role="group" aria-label="Confirm action">
              <div><strong>Confirm action on {m.network.toUpperCase()}:</strong> {m.action.replace("_", " ")}</div>
              <pre>{JSON.stringify(m.params, null, 1)}</pre>
              {m.status === "pending" ? (
                <div className="row">
                  <button className={m.action === "kill" ? "danger" : "primary"} onClick={() => decide(i, true)}>Confirm</button>
                  <button onClick={() => decide(i, false)}>Cancel</button>
                  <span className="muted">Typing “yes” does not confirm.</span>
                </div>
              ) : (
                <div className={m.status === "error" ? "neg" : "muted"}>{m.status.toUpperCase()} {m.result ?? ""}</div>
              )}
            </div>
          ) : (
            <div key={i} className={`msg ${m.kind}`}>
              {m.text || (busy && m.kind === "assistant" ? "…" : "")}
              {"sources" in m && m.sources && m.sources.length > 0 && <div className="sources">Sources: {m.sources.map((x, i) => <span key={x}>{i > 0 && ", "}{sourceLink(x)}</span>)}</div>}
            </div>
          ),
        )}
        <div ref={endRef} />
      </div>
      <form className="chat-input" onSubmit={(e) => { e.preventDefault(); send(); }}>
        <label htmlFor="chatbox" className="sr-only">Message</label>
        <textarea id="chatbox" value={input} onChange={(e) => setInput(e.target.value)} placeholder="Ask about runs, positions, funding…"
          onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); } }} />
        <button className="primary" disabled={busy || !input.trim()}>Send</button>
      </form>
    </aside>
  );
}
