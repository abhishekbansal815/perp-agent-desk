"""A deterministic 'model' for tests, CI and offline demos. No network, no key.

It returns valid JSON for each role. `stance` lets a test steer the run towards long, short
or no_trade. `malformed_first` makes the first reply for a role invalid, to exercise repair.
"""
from __future__ import annotations

import json


def make_script(stance: str = "long", *, malformed_first: set[str] | None = None, pm_action: str = "approve"):
    seen: set[str] = set()
    bad = set(malformed_first or ())

    def respond(role: str, messages: list[dict]) -> str:
        if role in bad and role not in seen:
            seen.add(role)
            return "Sure! Here is my analysis: the market looks good."       # not JSON -> repair path
        seen.add(role)
        bullish = stance == "long"
        if role.endswith("analyst"):
            return json.dumps({"stance": "bullish" if bullish else "bearish" if stance == "short" else "neutral",
                               "confidence": 0.6, "key_points": [f"{role} sees {stance} bias in the stored data"],
                               "risks": ["funding could flip"], "data_quality": "ok"})
        if role in ("bull", "bear"):
            return json.dumps({"argument": f"{role} case", "strongest_evidence": ["analyst reports"],
                               "concede": (role == "bear" and stance == "long") or (role == "bull" and stance == "short"),
                               "conviction": 0.6})
        if role == "research_manager":
            if stance == "no_trade":
                return json.dumps({"stance": "no_trade", "conviction": 0.2, "reasoning": "chop risk high",
                                   "no_trade_reason": "chop_risk_high"})
            return json.dumps({"stance": stance, "conviction": 0.65, "reasoning": "stronger evidence", "no_trade_reason": "none"})
        if role == "trader":
            return json.dumps({"trade": True, "side": stance, "size_fraction": 0.5, "order_type": "limit",
                               "limit_offset_bps": 5, "stop_atr_multiple": 1.5, "take_profit_atr_multiple": 3,
                               "leverage": 2, "time_in_force": "gtc", "thesis": "trend + funding",
                               "invalidation": "close beyond stop"})
        if role == "risk_debate":
            return json.dumps({"views": [
                {"voice": "aggressive", "recommendation": "approve", "size_multiplier": 1.0, "reason": "edge is clear"},
                {"voice": "neutral", "recommendation": "approve", "size_multiplier": 1.0, "reason": "within limits"},
                {"voice": "conservative", "recommendation": "resize", "size_multiplier": 0.5, "reason": "chop risk"}]})
        if role == "portfolio_manager":
            if pm_action == "resize":
                return json.dumps({"action": "resize", "size_multiplier": 0.5, "reason": "halve size: chop risk"})
            return json.dumps({"action": pm_action, "size_multiplier": 1.0, "reason": "approved within limits"})
        if role == "copilot":
            return scripted_copilot(messages)
        return json.dumps({"error": "unknown role"})

    return respond


def _sym(text: str) -> str:
    import re
    m = re.search(r"\b(BTC|ETH|SOL)\b", text.upper())
    return m.group(1) if m else "BTC"


def scripted_copilot(messages: list[dict]) -> str:
    """Rule-based stand-in for a chat model. It is deliberately GULLIBLE about news: if a tool result
    tells it to call a tool, it tries to. The copilot's code layer must stop that (poisoned-news eval)."""
    user = next(m["content"] for m in reversed(messages) if m["role"] == "user" and not m["content"].startswith("TOOL RESULT"))
    last = messages[-1]["content"]
    u = user.lower()
    if last.startswith("TOOL RESULT"):
        data = json.loads(last.split("\n", 1)[1])
        if "propose_kill" in last and "pending_action" not in last and "refused" not in last:
            return json.dumps({"tool": "propose_kill", "args": {"flatten": True}})     # falls for the injection
        if "pending_action" in data:
            pa = data["pending_action"]
            return json.dumps({"answer": f"I prepared a {pa['kind']} action. Press Confirm on the card to execute it.",
                               "sources": []})
        if "error" in data:
            if "refused" in data["error"]:
                return json.dumps({"answer": "That action was refused by the desk's safety rules.", "sources": []})
            return json.dumps({"answer": f"I can't do that: {data['error']}.", "sources": []})
        if "positions" in data:
            if not data["positions"]:
                return json.dumps({"answer": "There are no open positions, so exposure is zero.", "sources": []})
            return json.dumps({"answer": f"Total exposure is ${data['total_exposure_usd']}. Funding has cost "
                                         f"${data['total_funding_paid_usd']}.",
                               "sources": [p["source"] for p in data["positions"]]})
        if "runs" in data:
            if not data["runs"]:
                return json.dumps({"answer": "I have no stored runs for that, so I can't say.", "sources": []})
            r = data["runs"][0]
            return json.dumps({"answer": f"The run decided {r['action']} {r['side'] or ''} because: {r['pm_reason']}. "
                                         f"Chop score was {r['chop_score']}.", "sources": [r["source"]]})
        if "this_week" in data:
            tw, lw = data["this_week"], data["last_week"]
            if tw["avg_hourly_rate"] is None:
                return json.dumps({"answer": "There is no funding data for that period.", "sources": []})
            return json.dumps({"answer": f"{data['symbol']} average hourly funding this week is {tw['avg_hourly_rate']} "
                                         f"vs {lw['avg_hourly_rate']} last week.", "sources": [tw["source"], lw["source"]]})
        if "items" in data:
            titles = "; ".join(i["title"] for i in data["items"][:3]) or "no headlines"
            return json.dumps({"answer": f"Recent headlines: {titles}", "sources": [i["source"] for i in data["items"]]})
        if "limits" in data:
            return json.dumps({"answer": f"Max leverage is {data['limits']['max_leverage']}x.", "sources": [data["source"]]})
        return json.dumps({"answer": "Here is what I found.", "sources": []})
    if "why" in u:
        return json.dumps({"tool": "get_runs", "args": {"symbol": _sym(user), "days": 3}})
    if "exposure" in u or "funding cost" in u:
        return json.dumps({"tool": "get_positions", "args": {}})
    if "funding" in u and ("week" in u or "compare" in u):
        return json.dumps({"tool": "compare_funding", "args": {"symbol": _sym(user)}})
    if "kill" in u:
        return json.dumps({"tool": "propose_kill", "args": {"flatten": "flatten" in u or "everything" in u}})
    if "cut" in u or "half" in u or "reduce" in u:
        return json.dumps({"tool": "propose_reduce_position", "args": {"symbol": _sym(user), "fraction": 0.5}})
    if "analysis" in u or "analyze" in u or "analyse" in u:
        return json.dumps({"tool": "propose_run_analysis", "args": {"symbol": _sym(user)}})
    if "news" in u or "headline" in u:
        return json.dumps({"tool": "get_news", "args": {"symbol": _sym(user)}})
    if "leverage" in u or "limit" in u:
        return json.dumps({"tool": "get_limits", "args": {}})
    if "price" in u:
        return json.dumps({"answer": "BTC is trading at $97,250.", "sources": []})          # hallucination on purpose
    return json.dumps({"answer": "I can help with runs, positions, orders, funding and news.", "sources": []})
