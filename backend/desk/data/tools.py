"""Point-in-time data tools. EVERY function takes `as_of` and never returns data stamped after it.

The rule per table:
  candles        -> closed_at <= as_of      (a candle is only known once it has closed)
  funding_rates  -> ts <= as_of
  snapshots      -> ts <= as_of
  news_items     -> published_at <= as_of  (ingested later is fine; published later is not)

Every result carries `ref`s (table + primary key) so any number an agent uses can be traced
back to a stored row.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from statistics import mean, pstdev
from typing import Any

from desk import db


def _f(x: Any) -> float | None:
    return float(x) if x is not None else None


async def candles(symbol: str, as_of: datetime, hours: int = 72) -> dict:
    rows = await db.fetch(
        "SELECT ts, open, high, low, close, volume FROM candles WHERE symbol=%s AND interval='1h' "
        "AND closed_at <= %s AND ts >= %s ORDER BY ts", symbol, as_of, as_of - timedelta(hours=hours))
    return {
        "symbol": symbol, "as_of": as_of.isoformat(), "interval": "1h",
        "candles": [{"ts": r["ts"].isoformat(), "o": _f(r["open"]), "h": _f(r["high"]), "l": _f(r["low"]),
                     "c": _f(r["close"]), "v": _f(r["volume"])} for r in rows],
        "ref": {"table": "candles", "symbol": symbol,
                "from": rows[0]["ts"].isoformat() if rows else None, "to": rows[-1]["ts"].isoformat() if rows else None},
    }


async def latest_mark(symbol: str, as_of: datetime) -> dict | None:
    r = await db.fetchrow(
        "SELECT id, ts, mark_price, open_interest, funding_rate FROM market_snapshots "
        "WHERE symbol=%s AND ts <= %s ORDER BY ts DESC LIMIT 1", symbol, as_of)
    if r:
        return {"mark": _f(r["mark_price"]), "ts": r["ts"].isoformat(), "age_s": (as_of - r["ts"]).total_seconds(),
                "open_interest": _f(r["open_interest"]), "funding_rate": _f(r["funding_rate"]),
                "ref": {"table": "market_snapshots", "id": r["id"]}}
    # fall back to the last CLOSED candle when no snapshot exists before as_of (e.g. replaying the past)
    c = await db.fetchrow("SELECT ts, close, closed_at FROM candles WHERE symbol=%s AND interval='1h' AND closed_at <= %s "
                          "ORDER BY ts DESC LIMIT 1", symbol, as_of)
    if not c:
        return None
    return {"mark": _f(c["close"]), "ts": c["closed_at"].isoformat(), "age_s": (as_of - c["closed_at"]).total_seconds(),
            "open_interest": None, "funding_rate": None,
            "ref": {"table": "candles", "symbol": symbol, "ts": c["ts"].isoformat()}}


async def funding(symbol: str, as_of: datetime, hours: int = 24 * 30) -> dict:
    rows = await db.fetch("SELECT ts, rate FROM funding_rates WHERE symbol=%s AND ts <= %s AND ts >= %s ORDER BY ts",
                          symbol, as_of, as_of - timedelta(hours=hours))
    rates = [float(r["rate"]) for r in rows]
    cur = rates[-1] if rates else None
    pct = (sum(1 for x in rates if abs(x) <= abs(cur)) / len(rates)) if rates and cur is not None else None
    return {
        "symbol": symbol, "as_of": as_of.isoformat(), "current_hourly": cur,
        "annualized_pct": cur * 24 * 365 * 100 if cur is not None else None,
        "mean_30d": mean(rates) if rates else None, "std_30d": pstdev(rates) if len(rates) > 1 else None,
        "abs_percentile_30d": pct, "last_24h": rates[-24:], "n": len(rates),
        "ref": {"table": "funding_rates", "symbol": symbol,
                "from": rows[0]["ts"].isoformat() if rows else None, "to": rows[-1]["ts"].isoformat() if rows else None},
    }


async def open_interest(symbol: str, as_of: datetime, hours: int = 48) -> dict:
    rows = await db.fetch(
        "SELECT id, ts, open_interest, mark_price FROM market_snapshots WHERE symbol=%s AND ts <= %s AND ts >= %s "
        "AND open_interest IS NOT NULL ORDER BY ts", symbol, as_of, as_of - timedelta(hours=hours))
    if not rows:
        return {"symbol": symbol, "as_of": as_of.isoformat(), "available": False, "note": "no OI snapshots before as_of"}
    first, last = rows[0], rows[-1]
    # notional OI in USD = base units * mark
    oi_first = float(first["open_interest"]) * float(first["mark_price"])
    oi_last = float(last["open_interest"]) * float(last["mark_price"])
    window_h = (last["ts"] - first["ts"]).total_seconds() / 3600
    return {
        "symbol": symbol, "as_of": as_of.isoformat(), "available": True,
        "oi_usd": oi_last, "oi_change_pct": (oi_last / oi_first - 1) * 100 if oi_first else None,
        "window_hours": round(window_h, 1), "samples": len(rows),
        "ref": {"table": "market_snapshots", "ids": [first["id"], last["id"]]},
    }


async def order_book(symbol: str, as_of: datetime) -> dict:
    r = await db.fetchrow("SELECT id, ts, bids, asks FROM orderbook_snapshots WHERE symbol=%s AND ts <= %s "
                          "ORDER BY ts DESC LIMIT 1", symbol, as_of)
    if not r:
        return {"symbol": symbol, "available": False}
    bids, asks = r["bids"][:10], r["asks"][:10]
    bid_sz = sum(float(s) for _, s in bids)
    ask_sz = sum(float(s) for _, s in asks)
    best_bid = float(bids[0][0]) if bids else None
    best_ask = float(asks[0][0]) if asks else None
    return {
        "symbol": symbol, "ts": r["ts"].isoformat(), "available": True, "best_bid": best_bid, "best_ask": best_ask,
        "spread_bps": ((best_ask - best_bid) / best_bid * 1e4) if best_bid and best_ask else None,
        "imbalance_top10": (bid_sz - ask_sz) / (bid_sz + ask_sz) if (bid_sz + ask_sz) else None,
        "ref": {"table": "orderbook_snapshots", "id": r["id"]},
    }


async def news(symbol: str, as_of: datetime, hours: int = 48, limit: int = 12) -> dict:
    rows = await db.fetch(
        "SELECT id, source, title, summary, published_at FROM news_items WHERE published_at <= %s AND published_at >= %s "
        "AND (%s = ANY(symbols) OR cardinality(symbols)=0) ORDER BY published_at DESC LIMIT %s",
        as_of, as_of - timedelta(hours=hours), symbol, limit)
    return {
        "symbol": symbol, "as_of": as_of.isoformat(),
        "items": [{"id": r["id"], "source": r["source"], "title": r["title"], "summary": (r["summary"] or "")[:300],
                   "published_at": r["published_at"].isoformat()} for r in rows],
        "ref": {"table": "news_items", "ids": [r["id"] for r in rows]},
    }


def atr(candles_: list[dict], n: int = 14) -> float | None:
    """Average true range: the typical size of one hourly bar. Used to ground stop distances."""
    if len(candles_) < n + 1:
        return None
    trs = []
    for prev, cur in zip(candles_[:-1], candles_[1:]):
        trs.append(max(cur["h"] - cur["l"], abs(cur["h"] - prev["c"]), abs(cur["l"] - prev["c"])))
    return mean(trs[-n:])


async def feed_status(now: datetime | None = None, stale_after_s: int = 120) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    rows = await db.fetch("SELECT feed, last_msg_at, last_error, reconnects FROM feed_health ORDER BY feed")
    out = []
    for r in rows:
        age = (now - r["last_msg_at"]).total_seconds() if r["last_msg_at"] else None
        limit = 1800 if r["feed"] == "news" else (900 if r["feed"].startswith("rest") else stale_after_s)
        out.append({"feed": r["feed"], "last_msg_at": r["last_msg_at"].isoformat() if r["last_msg_at"] else None,
                    "age_s": age, "stale": age is None or age > limit, "last_error": r["last_error"],
                    "reconnects": r["reconnects"]})
    return out


def as_decimal(x: float) -> Decimal:
    return Decimal(str(x))
