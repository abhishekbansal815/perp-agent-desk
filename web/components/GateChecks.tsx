"use client";

export default function GateChecks({ checks }: { checks: { name: string; passed: boolean; detail: string }[] }) {
  return (
    <div role="list" aria-label="Risk gate checks">
      {checks.map((c) => (
        <div key={c.name} className="check" role="listitem">
          <span className={c.passed ? "pos" : "neg"}>{c.passed ? "✔ PASS" : "✘ FAIL"}</span>
          <span style={{ minWidth: 170 }}>{c.name}</span>
          <span className="muted">{c.detail}</span>
        </div>
      ))}
    </div>
  );
}
