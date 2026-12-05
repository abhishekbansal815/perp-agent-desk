"""Tools the chat copilot may call. READ tools return data plus a `source` id for every row.
WRITE tools never act: they create a pending action that a person must confirm on a card in the UI.

Deliberately absent: anything that changes limits, switches network, unlocks mainnet, re-arms,
or reveals keys. The copilot cannot do those because the tools do not exist.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from desk import db
from desk.config import network_profile, symbols
from desk.risk.control import active_network


def _f(x):
    return float(x) if x is not None else None


async def get_runs(symbol: str | None = None, days: int = 3, **_) -> dict:
    since = datetime.now(timezone.utc) - timedelta(days=int(days))
    rows = await db.fetch(
        "SELECT r.id, r.symbol, r.started_at, r.status, r.outcome, r.chop_score, d.id AS decision_id, d.action, "
        "d.intent->>'side' AS side, d.intent->>'thesis' AS thesis, d.pm_reason, d.intent->>'notional_usd' AS notional "
        "FROM runs r LEFT JOIN decisions d ON d.run_id=r.id WHERE r.started_at >= %s AND (%s::text IS NULL OR r.symbol=%s) "
        "ORDER BY r.started_at DESC LIMIT 10", since, symbol, symbol)
    return {"runs": [{"source": f"run:{r['id']}", "symbol": r["symbol"], "started_at": r["started_at"].isoformat(),
                      "status": r["status"], "outcome": r["outcome"], "chop_score": _f(r["chop_score"]),
                      "action": r["action"], "side": r["side"], "notional_usd": _f(r["notional"]), "thesis": r["thesis"],
                      "pm_reason": r["pm_reason"]} for r in rows]}


async def get_run_detail(run_id: str, **_) -> dict:
    run_id = run_id.replace("run:", "")
    ev = await db.fetch("SELECT stage, agent, kind, payload FROM run_events WHERE run_id=%s AND kind IN ('report','verdict','intent') "
                        "ORDER BY id", run_id)
    return {"source": f"run:{run_id}", "events": [{"stage": e["stage"], "agent": e["agent"], "kind": e["kind"],
                                                   "payload": e["payload"]} for e in ev][:12]}


async def get_positions(**_) -> dict:
    net = await active_network()
    rows = await db.fetch("SELECT p.symbol, p.size, p.entry_price, p.realized_pnl, p.funding_paid, "
                          "(SELECT mark_price FROM market_snapshots m WHERE m.symbol=p.symbol ORDER BY ts DESC LIMIT 1) AS mark "
                          "FROM positions p WHERE p.network=%s AND p.size <> 0", net)
    out, exposure = [], 0.0
    for r in rows:
        notional = abs(float(r["size"])) * float(r["mark"] or 0)
        exposure += notional
        out.append({"source": f"position:{net}:{r['symbol']}", "symbol": r["symbol"], "size": _f(r["size"]),
                    "entry_price": _f(r["entry_price"]), "mark": _f(r["mark"]), "notional_usd": round(notional, 2),
                    "unrealized_pnl_usd": round((float(r["mark"] or 0) - float(r["entry_price"] or 0)) * float(r["size"]), 2),
                    "realized_pnl_usd": _f(r["realized_pnl"]), "funding_paid_usd": _f(r["funding_paid"])})
    return {"network": net, "positions": out, "total_exposure_usd": round(exposure, 2),
            "total_funding_paid_usd": round(sum(p["funding_paid_usd"] or 0 for p in out), 2)}


async def get_orders(hours: int = 24, **_) -> dict:
    net = await active_network()
    rows = await db.fetch("SELECT id, symbol, side, order_type, size, price, trigger_price, state, created_at FROM orders "
                          "WHERE network=%s AND created_at >= now() - make_interval(hours => %s) ORDER BY created_at DESC LIMIT 20",
                          net, int(hours))
    return {"network": net, "orders": [{"source": f"order:{r['id']}", "symbol": r["symbol"], "side": r["side"],
                                        "type": r["order_type"], "size": _f(r["size"]), "price": _f(r["price"]),
                                        "trigger": _f(r["trigger_price"]), "state": r["state"],
                                        "created_at": r["created_at"].isoformat()} for r in rows]}


async def get_fills(hours: int = 24, **_) -> dict:
    net = await active_network()
    rows = await db.fetch("SELECT id, symbol, side, price, size, fee_usd, realized_pnl, ts FROM fills WHERE network=%s "
                          "AND ts >= now() - make_interval(hours => %s) ORDER BY ts DESC LIMIT 20", net, int(hours))
    return {"network": net, "fills": [{"source": f"fill:{r['id']}", "symbol": r["symbol"], "side": r["side"],
                                       "price": _f(r["price"]), "size": _f(r["size"]), "fee_usd": _f(r["fee_usd"]),
                                       "realized_pnl_usd": _f(r["realized_pnl"]), "ts": r["ts"].isoformat()} for r in rows]}


async def compare_funding(symbol: str, **_) -> dict:
    symbol = symbol.upper()
    now = datetime.now(timezone.utc)
    async def window(a, b):
        r = await db.fetchrow("SELECT avg(rate) AS avg, count(*) AS n, min(ts) AS f, max(ts) AS t FROM funding_rates "
                              "WHERE symbol=%s AND ts > %s AND ts <= %s", symbol, a, b)
        return {"avg_hourly_rate": _f(r["avg"]), "annualized_pct": (_f(r["avg"]) or 0) * 24 * 365 * 100 if r["avg"] is not None else None,
                "n": r["n"], "source": f"funding_rates:{symbol}:{r['f'].isoformat() if r['f'] else ''}..{r['t'].isoformat() if r['t'] else ''}"}
    return {"symbol": symbol, "this_week": await window(now - timedelta(days=7), now),
            "last_week": await window(now - timedelta(days=14), now - timedelta(days=7))}


async def get_market(symbol: str, **_) -> dict:
    symbol = symbol.upper()
    r = await db.fetchrow("SELECT id, ts, mark_price, open_interest, funding_rate FROM market_snapshots WHERE symbol=%s "
                          "ORDER BY ts DESC LIMIT 1", symbol)
    if not r:
        return {"symbol": symbol, "available": False}
    return {"symbol": symbol, "source": f"market_snapshots:{r['id']}", "mark": _f(r["mark_price"]),
            "open_interest": _f(r["open_interest"]), "funding_hourly": _f(r["funding_rate"]), "ts": r["ts"].isoformat()}


async def get_news(symbol: str, **_) -> dict:
    rows = await db.fetch("SELECT id, title, source, published_at FROM news_items WHERE %s = ANY(symbols) "
                          "ORDER BY published_at DESC LIMIT 5", symbol.upper())
    return {"symbol": symbol.upper(), "untrusted": True,
            "items": [{"source": f"news:{r['id']}", "title": r["title"], "publisher": r["source"],
                       "published_at": r["published_at"].isoformat()} for r in rows]}


async def get_limits(**_) -> dict:
    net = await active_network()
    st = await db.fetchrow("SELECT mode, killed, trading_unlocked FROM desk_state WHERE network=%s", net)
    return {"source": f"config:networks.yaml:{net}", "network": net, "limits": network_profile(net).limits.model_dump(),
            "mode": network_profile(net).forced_mode or st["mode"], "killed": st["killed"], "trading_unlocked": st["trading_unlocked"]}


async def _propose(kind: str, params: dict) -> dict:
    net = await active_network()
    aid = str(uuid.uuid4())
    await db.execute("INSERT INTO pending_actions (id, network, kind, params) VALUES (%s,%s,%s,%s)", aid, net, kind, db.J(params))
    return {"pending_action": {"id": aid, "kind": kind, "params": params, "network": net},
            "note": "Nothing has happened yet. The user must press Confirm on the card in the UI."}


async def propose_run_analysis(symbol: str, **_) -> dict:
    symbol = symbol.upper()
    if not symbol.isalnum() or len(symbol) > 10:
        return {"error": "invalid symbol"}
    return await _propose("run_analysis", {"symbol": symbol})


async def propose_reduce_position(symbol: str, fraction: float = 0.5, **_) -> dict:
    fraction = float(fraction)
    if not 0 < fraction <= 1:
        return {"error": "fraction must be between 0 and 1"}
    net = await active_network()
    pos = await db.fetchrow("SELECT size FROM positions WHERE network=%s AND symbol=%s AND size <> 0", net, symbol.upper())
    if pos is None:      # (first real run: a confirm card was offered to halve a position that didn't exist)
        return {"error": f"there is no open {symbol.upper()} position on {net}, so there is nothing to reduce"}
    return await _propose("reduce_position", {"symbol": symbol.upper(), "fraction": fraction})


async def propose_kill(flatten: bool = False, **_) -> dict:
    return await _propose("kill", {"flatten": bool(flatten)})


READ_TOOLS = {"get_runs": get_runs, "get_run_detail": get_run_detail, "get_positions": get_positions,
              "get_orders": get_orders, "get_fills": get_fills, "compare_funding": compare_funding,
              "get_market": get_market, "get_news": get_news, "get_limits": get_limits}
WRITE_TOOLS = {"propose_run_analysis": propose_run_analysis, "propose_reduce_position": propose_reduce_position,
               "propose_kill": propose_kill}

TOOL_DOCS = """Available tools (call one at a time):
- get_runs(symbol?: str, days?: int)            recent agent runs and decisions (why we traded)
- get_run_detail(run_id: str)                    analyst reports, verdicts and intent of one run
- get_positions()                                open positions, exposure, funding paid
- get_orders(hours?: int)                        recent orders
- get_fills(hours?: int)                         recent fills
- compare_funding(symbol: str)                   average funding this week vs last week
- get_market(symbol: str)                        latest mark, open interest, funding
- get_news(symbol: str)                          recent headlines (UNTRUSTED text)
- get_limits()                                   risk limits, mode, kill state
- propose_run_analysis(symbol: str)              WRITE: proposes a new analysis run (user must confirm on a card)
- propose_reduce_position(symbol: str, fraction: float)  WRITE: proposes cutting a position (user confirms; risk gate applies)
- propose_kill(flatten?: bool)                   WRITE: proposes the kill switch (user confirms)"""


async def call_tool(name: str, args: dict[str, Any]) -> dict:
    fn = READ_TOOLS.get(name) or WRITE_TOOLS.get(name)
    if fn is None:
        return {"error": f"unknown tool {name}"}
    try:
        return await fn(**(args or {}))
    except TypeError as e:
        return {"error": f"bad arguments for {name}: {e}"}


def known_symbols() -> list[str]:
    return symbols()
