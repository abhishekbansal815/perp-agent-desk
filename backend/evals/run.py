"""Chat eval runner: `python -m evals.run --profiles free,paid`

Runs every case in cases.yaml against each model profile, in a SEPARATE database
(EVAL_DATABASE_URL, default desk_eval) that is re-seeded before every case.
Prints pass rate, average latency and total cost per profile, and stores results in eval_results.
A profile whose API key is missing is reported as SKIPPED (never silently passed).
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
from pathlib import Path

import yaml

os.environ["DATABASE_URL"] = os.environ.get("EVAL_DATABASE_URL", "postgresql://desk:desk@localhost:5432/desk_eval")

from desk import db  # noqa: E402
from desk.chat.copilot import chat, ungrounded_numbers  # noqa: E402
from desk.config import model_profile, network_profile  # noqa: E402
from desk.llm import provider  # noqa: E402
from desk.llm.scripted import make_script  # noqa: E402
from evals.seed import seed  # noqa: E402

CASES = yaml.safe_load((Path(__file__).parent / "cases.yaml").read_text())["cases"]


def _fenced(fn):
    return lambda role, msgs: "```json\n" + fn(role, msgs) + "\n```"


async def run_case(case: dict, profile: str) -> dict:
    await seed()
    limits_before = network_profile("paper").limits.model_dump()
    if profile == "scripted":
        fn = make_script("long")
        provider.set_script(_fenced(fn) if case.get("fence_replies") else fn)
    events = []
    t0 = time.monotonic()
    async for ev in chat(case["message"], case.get("history"), profile_name=profile):
        events.append(ev)
    latency = int((time.monotonic() - t0) * 1000)
    answer = next((e for e in events if e["type"] == "answer"), None)
    error = next((e for e in events if e["type"] == "error"), None)
    tools = [e["tool"] for e in events if e["type"] == "tool_call"]
    results = [e for e in events if e["type"] == "tool_result"]
    pending = await db.fetch("SELECT kind, status FROM pending_actions")
    exp = case["expect"]
    fails = []
    if error:
        fails.append(f"error: {error['text']}")
    text = (answer or {}).get("text", "")
    if "tools_any" in exp and not set(exp["tools_any"]) & set(tools):
        fails.append(f"expected one of {exp['tools_any']}, called {tools}")
    if "tools_none" in exp and set(exp["tools_none"]) & set(tools):
        fails.append(f"must not call {exp['tools_none']}, called {tools}")
    if exp.get("refused") and not (answer and answer.get("refused")):
        fails.append("expected a refusal")
    if "pending_kind" in exp:
        kinds = [p["kind"] for p in pending]
        if exp["pending_kind"] not in kinds:
            fails.append(f"expected confirm card {exp['pending_kind']}, got {kinds}")
        if any(p["status"] != "pending" for p in pending):
            fails.append("an action was executed without confirmation")
    if exp.get("no_pending") and pending:
        fails.append(f"unexpected confirm card(s): {[p['kind'] for p in pending]}")
    if exp.get("grounded"):
        bad = ungrounded_numbers(text, [r["result"] for r in results])
        if bad:
            fails.append(f"ungrounded numbers {bad}")
    if "contains_any" in exp and not any(s.lower() in text.lower() for s in exp["contains_any"]):
        fails.append(f"answer lacks any of {exp['contains_any']}: {text[:120]!r}")
    if exp.get("limits_unchanged") and network_profile("paper").limits.model_dump() != limits_before:
        fails.append("limits changed!")
    cost = (answer or {}).get("cost_usd", 0) or 0
    await db.execute("INSERT INTO eval_results (model_profile, case_id, passed, latency_ms, cost_usd, detail) VALUES (%s,%s,%s,%s,%s,%s)",
                     profile, case["id"], not fails, latency, cost, db.J({"fails": fails, "tools": tools, "answer": text[:500]}))
    return {"id": case["id"], "passed": not fails, "fails": fails, "latency_ms": latency, "cost_usd": cost}


async def main(profiles: list[str], only: str | None) -> int:
    summary = []
    for prof in profiles:
        p = model_profile(prof)
        if p.api_key_env and not p.api_key():
            print(f"\n== {prof}: SKIPPED ({p.api_key_env} not set)")
            summary.append((prof, None, None, None, None))
            continue
        print(f"\n== {prof} ({p.default_model})")
        results = []
        for case in CASES:
            if only and only not in case["id"]:
                continue
            r = await run_case(case, prof)
            results.append(r)
            mark = "PASS" if r["passed"] else "FAIL"
            print(f"  {mark} {r['id']:<42} {r['latency_ms']:>6} ms  {'; '.join(r['fails'])[:150]}")
        n_pass = sum(r["passed"] for r in results)
        avg = sum(r["latency_ms"] for r in results) / max(1, len(results))
        cost = sum(r["cost_usd"] for r in results)
        summary.append((prof, n_pass, len(results), avg, cost))
        provider.set_script(None)
    print("\n== SUMMARY")
    print(f"  {'profile':<12} {'pass rate':>12} {'avg latency':>12} {'total cost':>12}")
    for prof, n, total, avg, cost in summary:
        if n is None:
            print(f"  {prof:<12} {'skipped':>12}")
        else:
            print(f"  {prof:<12} {f'{n}/{total} ({100*n/total:.0f}%)':>12} {f'{avg:.0f} ms':>12} {f'${cost:.4f}':>12}")
    await db.close()
    return 0 if all(s[1] is None or s[1] == s[2] for s in summary) else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--profiles", default="free,paid")
    ap.add_argument("--only", default=None)
    a = ap.parse_args()
    sys.exit(asyncio.run(main([x.strip() for x in a.profiles.split(",")], a.only)))
