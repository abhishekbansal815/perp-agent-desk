"""Test setup: a real PostgreSQL database (desk_test), wiped before each test.

CI starts Postgres as a GitHub Actions service; locally `docker compose up db` is enough.
No network calls: the Lighter REST client is replaced by FakeRest below.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

os.environ.setdefault("DATABASE_URL", os.environ.get("TEST_DATABASE_URL", "postgresql://desk:desk@localhost:5432/desk_test"))
os.environ.setdefault("MODEL_PROFILE", "scripted")
os.environ.setdefault("NETWORK_PROFILE", "paper")

from desk import db  # noqa: E402

TABLES = ["desk_settings", "paper_venue_orders", "paper_venue_positions", "paper_venue_fills", "eval_results", "pending_actions", "reconciliations", "fills", "order_events", "orders", "positions",
          "decision_scores", "decisions", "llm_calls", "run_events", "runs", "feed_health", "backfill_cursors",
          "news_items", "orderbook_snapshots", "market_snapshots", "funding_rates", "candles", "desk_state"]


@pytest.fixture(autouse=True)
async def clean_db():
    await db.migrate()
    async with db.conn() as c:
        await c.execute("ALTER TABLE audit_log DISABLE TRIGGER audit_log_no_update")
        await c.execute("TRUNCATE audit_log RESTART IDENTITY")
        await c.execute("ALTER TABLE audit_log ENABLE TRIGGER audit_log_no_update")
        await c.execute(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE")
    await db.migrate()           # re-seed desk_state
    yield
    await db.close()


class FakeRest:
    """Deterministic stand-in for LighterRest: hourly candles + funding over any window."""

    def __init__(self, base_price: float = 100.0):
        self.base = base_price
        self.calls = 0

    async def candles(self, symbol, resolution, start, end):
        self.calls += 1
        out, t = [], start.replace(minute=0, second=0, microsecond=0)
        while t < end:
            p = self.base + (t.timestamp() / 3600) % 24
            out.append({"ts": t, "open": Decimal(str(p)), "high": Decimal(str(p + 1)), "low": Decimal(str(p - 1)),
                        "close": Decimal(str(p + 0.5)), "volume": Decimal("10")})
            t += timedelta(hours=1)
        return out

    async def fundings(self, symbol, start, end):
        self.calls += 1
        out, t = [], start.replace(minute=0, second=0, microsecond=0)
        while t < end:
            out.append({"ts": t, "rate": Decimal("0.0001")})
            t += timedelta(hours=1)
        return out


@pytest.fixture
def fake_rest():
    return FakeRest()


@pytest.fixture
def now():
    return datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
