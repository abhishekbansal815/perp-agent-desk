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
            return json.dumps({"answer": "I can only answer from tool results.", "tool": None})
        return json.dumps({"error": "unknown role"})

    return respond
