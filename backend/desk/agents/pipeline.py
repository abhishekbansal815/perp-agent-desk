"""The agent pipeline (reference design, built by hand, no agent framework):

  1. Analysts (parallel): market, derivatives, news. Each reads its OWN tools (code calls them with as_of).
  2. Bull vs Bear debate, up to N rounds; stops early when one side concedes.
     Research Manager picks long / short / no_trade (no_trade must name a reason).
  3. Trader: LLM picks size/type/ATR multiples -> CODE builds a typed OrderIntent from stored data.
  4. Risk debate: aggressive / neutral / conservative views.
  5. Portfolio Manager: approve / resize / reject, with the desk's scored history in view.

Output: a `decisions` row (approve | resize | reject | no_trade). Nothing is sent to the venue here:
execution is the desk service's job and always goes through the risk gate.
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from desk import db
from desk.agents import prompts
from desk.agents.chop_score import compute as compute_chop
from desk.agents.events import emit
from desk.agents.schemas import (AnalystReport, DebateTurn, OrderIntent, PMDecision, ResearchVerdict, RiskDebate,
                                 TraderPlan)
from desk.common.logging import run_id_var
from desk.config import model_profile, network_profile, settings
from desk.data import tools
from desk.llm.provider import BudgetExceeded, LLMClient, LLMUnavailable
from desk.llm.structured import SchemaFailure, call_structured

logger = logging.getLogger(__name__)

DEBATE_ROUNDS = 2


def _j(obj: Any) -> str:
    return json.dumps(obj, default=str, separators=(",", ":"))


async def gather_data(symbol: str, as_of: datetime) -> dict:
    candles = await tools.candles(symbol, as_of, hours=72)
    mark = await tools.latest_mark(symbol, as_of)
    funding = await tools.funding(symbol, as_of)
    oi = await tools.open_interest(symbol, as_of, hours=24)
    book = await tools.order_book(symbol, as_of)
    news = await tools.news(symbol, as_of)
    closes = [c["c"] for c in candles["candles"]]
    atr = tools.atr(candles["candles"])
    chop = compute_chop(funding["abs_percentile_30d"], oi.get("oi_change_pct") if oi.get("available") else None,
                        closes[-25:])
    return {"candles": candles, "mark": mark, "funding": funding, "oi": oi, "book": book, "news": news,
            "atr": atr, "chop": chop}


def _candle_summary(c: dict) -> dict:
    cs = c["candles"]
    if not cs:
        return {"available": False}
    closes = [x["c"] for x in cs]
    return {"available": True, "last_close": closes[-1], "change_24h_pct": (closes[-1] / closes[-25] - 1) * 100 if len(closes) > 25 else None,
            "change_72h_pct": (closes[-1] / closes[0] - 1) * 100, "high_72h": max(x["h"] for x in cs),
            "low_72h": min(x["l"] for x in cs), "last_12_closes": closes[-12:], "ref": c["ref"]}


async def _analysts(llm: LLMClient, run_id: str, symbol: str, d: dict) -> dict[str, AnalystReport]:
    market_in = {"symbol": symbol, "candles_1h": _candle_summary(d["candles"]), "atr_1h": d["atr"], "order_book": d["book"],
                 "mark": d["mark"]}
    deriv_in = {"symbol": symbol, "funding": {k: v for k, v in d["funding"].items() if k != "last_24h"},
                "funding_last_24h": d["funding"]["last_24h"], "open_interest": d["oi"], "chop_score": d["chop"].as_dict()}
    news_items = "\n".join(f"- [{i['published_at']}] ({i['source']}) {i['title']}: {i['summary']}" for i in d["news"]["items"])
    news_in = f"Symbol: {symbol}\n<untrusted>\n{news_items or '(no news in window)'}\n</untrusted>"

    async def one(role: str, system: str, user: str) -> tuple[str, AnalystReport]:
        await emit(run_id, "analysts", "status", {"state": "running"}, agent=role)
        rep, attempts = await call_structured(llm, role, system, user, AnalystReport)
        await emit(run_id, "analysts", "report", {"report": rep.model_dump(), "attempts": attempts}, agent=role)
        return role, rep

    results = await asyncio.gather(
        one("market_analyst", prompts.MARKET_ANALYST, _j(market_in)),
        one("derivatives_analyst", prompts.DERIVATIVES_ANALYST, _j(deriv_in)),
        one("news_analyst", prompts.NEWS_ANALYST, news_in),
    )
    return dict(results)


async def _debate(llm: LLMClient, run_id: str, reports: dict, chop: dict) -> ResearchVerdict:
    ctx = {"analyst_reports": {k: v.model_dump() for k, v in reports.items()}, "chop_score": chop}
    transcript: list[dict] = []
    for rnd in range(1, DEBATE_ROUNDS + 1):
        for side, system in (("bull", prompts.BULL), ("bear", prompts.BEAR)):
            user = _j({**ctx, "round": rnd, "transcript": transcript})
            turn, _ = await call_structured(llm, side, system, user, DebateTurn, temperature=0.4)
            transcript.append({"side": side, "round": rnd, **turn.model_dump()})
            await emit(run_id, "debate", "debate", {"side": side, "round": rnd, **turn.model_dump()}, agent=side)
            if turn.concede:
                break
        if any(t["concede"] for t in transcript):
            break                                             # stopping rule: a side conceded
    verdict, _ = await call_structured(llm, "research_manager", prompts.RESEARCH_MANAGER,
                                       _j({**ctx, "transcript": transcript}), ResearchVerdict)
    await emit(run_id, "debate", "verdict", verdict.model_dump(), agent="research_manager")
    return verdict


def build_intent(symbol: str, plan: TraderPlan, d: dict, max_order_notional: float) -> OrderIntent:
    """Turn the LLM's plan into exact prices. Every level comes from the stored mark and ATR."""
    mark = d["mark"]["mark"]
    atr = d["atr"] or mark * 0.01                        # no ATR yet -> assume 1% hourly range (flagged in evidence)
    sign = 1 if plan.side == "long" else -1
    entry = mark if plan.order_type == "market" else mark * (1 - sign * plan.limit_offset_bps / 1e4)
    stop = entry - sign * plan.stop_atr_multiple * atr
    tp = entry + sign * plan.take_profit_atr_multiple * atr
    return OrderIntent(
        symbol=symbol, side=plan.side, notional_usd=round(plan.size_fraction * max_order_notional, 2),
        order_type=plan.order_type, limit_price=None if plan.order_type == "market" else entry,
        leverage=plan.leverage, stop_loss=stop, take_profit=tp, reduce_only=False, time_in_force=plan.time_in_force,
        thesis=plan.thesis or "n/a", invalidation=plan.invalidation or f"stop at {stop:.4f}",
        mark_at_intent=mark, mark_ts=d["mark"]["ts"], atr=d["atr"],
        evidence={"mark": d["mark"]["ref"], "candles": d["candles"]["ref"], "funding": d["funding"]["ref"],
                  "oi": d["oi"].get("ref"), "atr_assumed": d["atr"] is None,
                  "derived": {"entry": entry, "stop": f"entry - side*{plan.stop_atr_multiple}*ATR",
                              "take_profit": f"entry + side*{plan.take_profit_atr_multiple}*ATR"}},
    )


async def past_results(network: str, symbol: str, limit: int = 10) -> dict:
    rows = await db.fetch(
        "SELECT d.created_at, d.symbol, d.action, d.intent->>'side' AS side, s.net_pnl_usd, s.fees_usd, s.funding_usd "
        "FROM decision_scores s JOIN decisions d ON d.id=s.decision_id WHERE d.network=%s "
        "ORDER BY d.created_at DESC LIMIT %s", network, limit)
    same = [r for r in rows if r["symbol"] == symbol]
    return {
        "recent": [{"at": r["created_at"].isoformat(), "symbol": r["symbol"], "side": r["side"], "action": r["action"],
                    "net_pnl_usd": float(r["net_pnl_usd"])} for r in rows],
        "total_net_pnl_usd": sum(float(r["net_pnl_usd"]) for r in rows),
        "symbol_net_pnl_usd": sum(float(r["net_pnl_usd"]) for r in same),
        "hit_rate": (sum(1 for r in rows if float(r["net_pnl_usd"]) > 0) / len(rows)) if rows else None,
        "n": len(rows),
    }


async def exposure(network: str) -> dict:
    rows = await db.fetch("SELECT symbol, size, entry_price FROM positions WHERE network=%s AND size <> 0", network)
    return {"positions": [{"symbol": r["symbol"], "size": float(r["size"]), "entry": float(r["entry_price"] or 0)} for r in rows]}


async def run_pipeline(symbol: str, as_of: datetime | None = None, *, network: str | None = None,
                       model_profile_name: str | None = None, run_id: str | None = None) -> dict:
    as_of = as_of or datetime.now(timezone.utc)
    network = network or settings().network_profile
    prof = model_profile(model_profile_name)
    run_id = run_id or str(uuid.uuid4())
    run_id_var.set(run_id)
    limits = network_profile(network).limits
    await db.execute("INSERT INTO runs (id, symbol, as_of, network, model_profile, status) VALUES (%s,%s,%s,%s,%s,'running')",
                     run_id, symbol, as_of, network, prof.name)
    llm = LLMClient(prof, run_id=run_id)
    # status starts as "failed": a run is only "completed" if it reaches a return below. (Bug found on the first
    # real run: an unexpected error left the default "completed" with 0 tokens and no decision.)
    outcome, status, err, decision = None, "failed", None, None
    try:
        await emit(run_id, "data", "status", {"state": "loading", "as_of": as_of.isoformat()})
        d = await gather_data(symbol, as_of)
        if d["mark"] is None:
            raise RuntimeError(f"no market data for {symbol} at or before {as_of.isoformat()}")
        chop = d["chop"].as_dict()
        await db.execute("UPDATE runs SET chop_score=%s, chop_detail=%s WHERE id=%s", chop["score"], db.J(chop), run_id)
        await emit(run_id, "data", "status", {"state": "ready", "mark": d["mark"], "chop_score": chop,
                                              "mark_age_s": d["mark"]["age_s"]})

        reports = await _analysts(llm, run_id, symbol, d)
        verdict = await _debate(llm, run_id, reports, chop)

        decision_id = str(uuid.uuid4())
        if verdict.stance == "no_trade":
            outcome = "no_trade"
            await _record_decision(decision_id, run_id, network, symbol, "no_trade", None,
                                   f"research manager: {verdict.no_trade_reason}", d)
            await emit(run_id, "decision", "verdict", {"action": "no_trade", "reason": verdict.no_trade_reason})
            decision = {"id": decision_id, "action": "no_trade"}
            status = "completed"
            return {"run_id": run_id, "outcome": outcome, "decision": decision}

        plan, _ = await call_structured(llm, "trader", prompts.TRADER,
                                        _j({"verdict": verdict.model_dump(), "chop_score": chop, "mark": d["mark"],
                                            "atr_1h": d["atr"], "max_order_notional_usd": limits.max_order_notional_usd,
                                            "max_leverage": limits.max_leverage}), TraderPlan)
        if not plan.trade:
            outcome = "no_trade"
            await _record_decision(decision_id, run_id, network, symbol, "no_trade", None, "trader declined", d)
            await emit(run_id, "trader", "intent", {"trade": False, "thesis": plan.thesis})
            decision = {"id": decision_id, "action": "no_trade"}
            status = "completed"
            return {"run_id": run_id, "outcome": outcome, "decision": decision}
        if plan.side != verdict.stance:
            plan.side = verdict.stance                       # the trader executes the verdict; it cannot flip it
        intent = build_intent(symbol, plan, d, limits.max_order_notional_usd)
        await emit(run_id, "trader", "intent", intent.model_dump(), agent="trader")

        risk, _ = await call_structured(llm, "risk_debate", prompts.RISK_DEBATE,
                                        _j({"intent": intent.model_dump(), "chop_score": chop,
                                            "limits": limits.model_dump()}), RiskDebate)
        for v in risk.views:
            await emit(run_id, "risk", "debate", v.model_dump(), agent=f"risk_{v.voice}")

        history = await past_results(network, symbol)
        pm, _ = await call_structured(llm, "portfolio_manager", prompts.PORTFOLIO_MANAGER,
                                      _j({"intent": intent.model_dump(), "risk_views": [v.model_dump() for v in risk.views],
                                          "chop_score": chop, "past_results": history,
                                          "exposure": await exposure(network)}), PMDecision)
        final = intent
        if pm.action == "resize":
            final = intent.model_copy(update={"notional_usd": round(intent.notional_usd * pm.size_multiplier, 2)})
        await _record_decision(decision_id, run_id, network, symbol, pm.action,
                               final.model_dump() if pm.action != "reject" else intent.model_dump(), pm.reason, d)
        outcome = "trade" if pm.action in ("approve", "resize") else "rejected"
        await emit(run_id, "pm", "verdict", {"action": pm.action, "size_multiplier": pm.size_multiplier,
                                             "reason": pm.reason, "final_intent": final.model_dump()}, agent="portfolio_manager")
        decision = {"id": decision_id, "action": pm.action, "intent": final.model_dump()}
        status = "completed"
        return {"run_id": run_id, "outcome": outcome, "decision": decision}
    except BudgetExceeded as e:
        status, err = "budget_exceeded", str(e)
        await emit(run_id, "run", "error", {"error": err, "budget_exceeded": True})
        return {"run_id": run_id, "outcome": None, "error": err, "status": status}
    except (SchemaFailure, LLMUnavailable, RuntimeError) as e:
        status, err = "failed", str(e)[:500]
        await emit(run_id, "run", "error", {"error": err})
        from desk.alerts import alert
        await alert(f"pipeline failed for {symbol}: {err}", kind="pipeline_failure")
        return {"run_id": run_id, "outcome": None, "error": err, "status": status}
    except asyncio.CancelledError:
        status, err = "interrupted", "run was cancelled (server stopped or restarted mid-run)"
        raise
    except Exception as e:                                   # anything unexpected: record it, never "completed"
        logger.exception("pipeline crashed")
        status, err = "failed", f"{type(e).__name__}: {str(e)[:450]}"
        await emit(run_id, "run", "error", {"error": err})
        return {"run_id": run_id, "outcome": None, "error": err, "status": status}
    finally:
        u = llm.budget.used
        await db.execute("UPDATE runs SET status=%s, outcome=%s, error=%s, tokens_in=%s, tokens_out=%s, cost_usd=%s, "
                         "finished_at=now() WHERE id=%s", status, outcome, err, u.tokens_in, u.tokens_out, u.cost_usd, run_id)
        await emit(run_id, "run", "status", {"state": status, "outcome": outcome, "tokens": u.tokens_in + u.tokens_out,
                                             "cost_usd": u.cost_usd})


async def _record_decision(decision_id: str, run_id: str, network: str, symbol: str, action: str, intent: dict | None,
                           reason: str, d: dict) -> None:
    await db.execute(
        "INSERT INTO decisions (id, run_id, network, symbol, action, intent, pm_reason, entry_mark, evidence) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        decision_id, run_id, network, symbol, action, db.J(intent) if intent else None, reason, d["mark"]["mark"],
        db.J({"mark": d["mark"]["ref"], "chop": d["chop"].as_dict(), "funding": d["funding"]["ref"]}))
