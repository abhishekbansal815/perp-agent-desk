"""Idempotent, resumable backfill of candles and funding.

Idempotent: rows are keyed by (symbol, interval, ts) / (symbol, ts) and inserted with
ON CONFLICT DO NOTHING, so running twice gives identical row counts.

Resumable: after every committed chunk we move a cursor in `backfill_cursors`. If the
process is killed midway, the next run starts from the cursor (minus a small overlap),
so there are no gaps and the overlap is absorbed by the conflict rule.

Gap check: `find_gaps()` lists missing hourly candles so the UI can show them.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
from datetime import datetime, timedelta, timezone

from desk import db
from desk.config import network_profile, symbols
from desk.data.lighter_rest import LighterRest

logger = logging.getLogger(__name__)

CHUNK = {"candles_1h": timedelta(hours=400), "funding": timedelta(hours=700)}  # under 500 / 750 per call
OVERLAP = timedelta(hours=2)


def _floor_hour(t: datetime) -> datetime:
    return t.replace(minute=0, second=0, microsecond=0)


async def _cursor(job: str, symbol: str) -> datetime | None:
    row = await db.fetchrow("SELECT cursor_ts FROM backfill_cursors WHERE job=%s AND symbol=%s", job, symbol)
    return row["cursor_ts"] if row else None


async def _set_cursor(c, job: str, symbol: str, ts: datetime) -> None:
    await c.execute(
        "INSERT INTO backfill_cursors (job, symbol, cursor_ts) VALUES (%s,%s,%s) "
        "ON CONFLICT (job, symbol) DO UPDATE SET cursor_ts=GREATEST(backfill_cursors.cursor_ts, EXCLUDED.cursor_ts), updated_at=now()",
        (job, symbol, ts),
    )


async def backfill_symbol(rest: LighterRest, symbol: str, days: int, *, now: datetime | None = None,
                          stop_after_chunks: int | None = None) -> dict:
    """Backfill one symbol. `stop_after_chunks` exists so tests can simulate a kill midway."""
    now = _floor_hour(now or datetime.now(timezone.utc))
    start_default = now - timedelta(days=days)
    stats = {"candles": 0, "funding": 0, "chunks": 0}

    for job in ("candles_1h", "funding"):
        cur = await _cursor(job, symbol)
        start = max(start_default, (cur - OVERLAP) if cur else start_default)
        while start < now:
            end = min(start + CHUNK[job], now)
            if job == "candles_1h":
                rows = await rest.candles(symbol, "1h", start, end)
                # only CLOSED candles: a candle opened at ts is complete at ts+1h
                rows = [r for r in rows if r["ts"] + timedelta(hours=1) <= now]
            else:
                rows = await rest.fundings(symbol, start, end)
                rows = [r for r in rows if r["ts"] <= now]
            async with db.tx() as c:
                for r in rows:
                    if job == "candles_1h":
                        cur_ = await c.execute(
                            "INSERT INTO candles (symbol, interval, ts, open, high, low, close, volume, closed_at) "
                            "VALUES (%s,'1h',%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                            (symbol, r["ts"], r["open"], r["high"], r["low"], r["close"], r["volume"],
                             r["ts"] + timedelta(hours=1)))
                    else:
                        cur_ = await c.execute(
                            "INSERT INTO funding_rates (symbol, ts, rate) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                            (symbol, r["ts"], r["rate"]))
                    stats["candles" if job == "candles_1h" else "funding"] += cur_.rowcount
                await _set_cursor(c, job, symbol, end)
            stats["chunks"] += 1
            logger.info("backfill %s %s %s..%s rows=%d", job, symbol, start, end, len(rows))
            if stop_after_chunks is not None and stats["chunks"] >= stop_after_chunks:
                raise KeyboardInterrupt("simulated kill")
            start = end
    return stats


async def find_gaps(symbol: str, since: datetime, until: datetime) -> list[datetime]:
    """Hourly candle timestamps that should exist but don't."""
    rows = await db.fetch(
        "SELECT gs AS missing FROM generate_series(%s::timestamptz, %s::timestamptz - interval '1 hour', interval '1 hour') gs "
        "LEFT JOIN candles c ON c.symbol=%s AND c.interval='1h' AND c.ts=gs WHERE c.ts IS NULL ORDER BY gs",
        _floor_hour(since), _floor_hour(until), symbol)
    return [r["missing"] for r in rows]


async def row_counts() -> dict:
    out = {}
    for t in ("candles", "funding_rates"):
        rows = await db.fetch(f"SELECT symbol, count(*) AS n FROM {t} GROUP BY symbol ORDER BY symbol")
        out[t] = {r["symbol"]: r["n"] for r in rows}
    return out


async def main(days: int) -> None:
    from desk.common.logging import setup_logging
    setup_logging()
    await db.migrate()
    rest = LighterRest(network_profile().market_data_url)
    try:
        for s in symbols():
            st = await backfill_symbol(rest, s, days)
            logger.info("done %s %s", s, st)
        print("row counts:", await row_counts())
    finally:
        await rest.close()
        await db.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30)
    asyncio.run(main(ap.parse_args().days))
