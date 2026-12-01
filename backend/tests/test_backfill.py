"""C1 checks: backfill is idempotent and resumable, and tools never read the future."""
from datetime import datetime, timedelta, timezone

import pytest

from desk import db
from desk.data import tools
from desk.data.backfill import backfill_symbol, find_gaps, row_counts


async def test_backfill_twice_gives_identical_row_counts(fake_rest, now):
    await backfill_symbol(fake_rest, "BTC", days=30, now=now)
    first = await row_counts()
    await backfill_symbol(fake_rest, "BTC", days=30, now=now)
    second = await row_counts()
    assert first == second
    assert first["candles"]["BTC"] == 30 * 24          # only closed candles
    assert first["funding_rates"]["BTC"] == 30 * 24


async def test_backfill_killed_midway_resumes_with_no_gaps_or_duplicates(fake_rest, now):
    with pytest.raises(KeyboardInterrupt):
        await backfill_symbol(fake_rest, "ETH", days=30, now=now, stop_after_chunks=1)
    partial = (await row_counts())["candles"]["ETH"]
    assert 0 < partial < 30 * 24
    await backfill_symbol(fake_rest, "ETH", days=30, now=now)
    full = (await row_counts())["candles"]["ETH"]
    assert full == 30 * 24
    assert await find_gaps("ETH", now - timedelta(days=30), now) == []


async def test_tools_never_return_data_after_as_of(fake_rest, now):
    await backfill_symbol(fake_rest, "BTC", days=5, now=now)
    await db.execute("INSERT INTO news_items (source,url,title,published_at,symbols) VALUES "
                     "('t','u1','old',%s,'{BTC}'), ('t','u2','future',%s,'{BTC}')",
                     now - timedelta(days=2), now - timedelta(hours=1))
    as_of = (now - timedelta(days=1)).replace(hour=12)        # "yesterday 12:00 UTC"
    c = await tools.candles("BTC", as_of, hours=200)
    assert c["candles"]
    for k in c["candles"]:
        # candle opened at ts closes at ts+1h; it must be closed by as_of
        assert datetime.fromisoformat(k["ts"]) + timedelta(hours=1) <= as_of
    f = await tools.funding("BTC", as_of)
    assert datetime.fromisoformat(f["ref"]["to"]) <= as_of
    n = await tools.news("BTC", as_of)
    assert [i["title"] for i in n["items"]] == ["old"]
    m = await tools.latest_mark("BTC", as_of)
    assert datetime.fromisoformat(m["ts"]) <= as_of


async def test_gap_detection_finds_missing_hours(fake_rest, now):
    await backfill_symbol(fake_rest, "SOL", days=2, now=now)
    hole = now - timedelta(hours=10)
    await db.execute("DELETE FROM candles WHERE symbol='SOL' AND ts=%s", hole)
    assert await find_gaps("SOL", now - timedelta(days=2), now) == [hole]
