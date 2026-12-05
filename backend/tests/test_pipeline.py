"""C2 checks: a run ends in an OrderIntent or an explicit no-trade, numbers trace to stored rows,
schema failures are repaired, and the budget stops a run cleanly."""
from datetime import timedelta

import pytest

from desk import db
from desk.agents.chop_score import compute, efficiency_ratio
from desk.agents.pipeline import run_pipeline
from desk.agents.scoring import score_due
from desk.data.backfill import backfill_symbol
from desk.llm import provider
from desk.llm.scripted import make_script


@pytest.fixture
async def seeded(fake_rest, now):
    await backfill_symbol(fake_rest, "BTC", days=31, now=now)
    await db.execute("INSERT INTO market_snapshots (symbol, ts, mark_price, open_interest, funding_rate, source) "
                     "VALUES ('BTC', %s, 100, 1000, 0.0001, 'rest'), ('BTC', %s, 101, 1100, 0.0001, 'rest')",
                     now - timedelta(hours=20), now - timedelta(minutes=1))
    yield now
    provider.set_script(None)


async def test_run_ends_in_order_intent_with_traceable_numbers(seeded):
    provider.set_script(make_script("long"))
    res = await run_pipeline("BTC", seeded, network="paper", model_profile_name="scripted")
    assert res["outcome"] == "trade"
    intent = res["decision"]["intent"]
    assert intent["side"] == "long" and intent["stop_loss"] < intent["limit_price"] < intent["take_profit"]
    # every price level traces to the stored mark row
    mark_ref = intent["evidence"]["mark"]
    row = await db.fetchrow("SELECT mark_price FROM market_snapshots WHERE id=%s", mark_ref["id"])
    assert float(row["mark_price"]) == intent["mark_at_intent"]
    run = await db.fetchrow("SELECT status, chop_score FROM runs WHERE id=%s", res["run_id"])
    assert run["status"] == "completed" and run["chop_score"] is not None


async def test_no_trade_is_a_valid_outcome(seeded):
    provider.set_script(make_script("no_trade"))
    res = await run_pipeline("BTC", seeded, network="paper", model_profile_name="scripted")
    assert res["outcome"] == "no_trade"
    d = await db.fetchrow("SELECT action FROM decisions WHERE run_id=%s", res["run_id"])
    assert d["action"] == "no_trade"


async def test_schema_failure_is_repaired(seeded):
    provider.set_script(make_script("short", malformed_first={"market_analyst", "trader"}))
    res = await run_pipeline("BTC", seeded, network="paper", model_profile_name="scripted")
    assert res["outcome"] == "trade" and res["decision"]["intent"]["side"] == "short"
    calls = await db.fetch("SELECT role FROM llm_calls WHERE run_id=%s AND role='trader'", res["run_id"])
    assert len(calls) == 2                       # first reply was rejected, second repaired it


async def test_budget_ends_run_cleanly(seeded, monkeypatch):
    provider.set_script(make_script("long"))
    from desk.config import model_profile
    prof = model_profile("scripted").model_copy(update={"run_budget_tokens": 2500})
    monkeypatch.setattr("desk.agents.pipeline.model_profile", lambda name=None: prof)
    res = await run_pipeline("BTC", seeded, network="paper", model_profile_name="scripted")
    run = await db.fetchrow("SELECT status, finished_at FROM runs WHERE id=%s", res["run_id"])
    assert run["status"] == "budget_exceeded" and run["finished_at"] is not None


async def test_decisions_are_scored_with_fees_and_funding(seeded):
    provider.set_script(make_script("long"))
    res = await run_pipeline("BTC", seeded - timedelta(days=2), network="paper", model_profile_name="scripted")
    await db.execute("UPDATE decisions SET created_at=%s WHERE run_id=%s", seeded - timedelta(days=2), res["run_id"])
    assert await score_due(now=seeded, horizon_hours=24) == 1
    s = await db.fetchrow("SELECT * FROM decision_scores")
    assert float(s["fees_usd"]) > 0
    assert float(s["net_pnl_usd"]) == pytest.approx(float(s["gross_pnl_usd"]) - float(s["fees_usd"]) + float(s["funding_usd"]))


def test_chop_score_is_high_when_funding_extreme_and_oi_rising():
    choppy = [100, 101, 100, 101, 100, 101, 100, 101, 100, 101] * 3
    trending = [100 + i for i in range(30)]
    high = compute(0.98, 8.0, choppy)
    low = compute(0.30, -2.0, trending)
    assert high.band == "high" and high.score > 60
    assert low.band == "low" and low.score < 35
    assert efficiency_ratio(trending) == 1.0
    assert compute(0.98, None, choppy).oi_available is False      # missing OI is flagged, not hidden


async def test_unexpected_error_is_recorded_as_failed_not_completed(seeded, monkeypatch):
    # Regression (first real run, Dec 2026): an error type the pipeline didn't list escaped, and the run was
    # saved as "completed" with 0 tokens and no decision.
    async def boom(*a, **k):
        raise ValueError("model 'llama-3.3-70b-versatile' not found")
    monkeypatch.setattr("desk.agents.pipeline._analysts", boom)
    provider.set_script(make_script("long"))
    res = await run_pipeline("BTC", seeded, network="paper", model_profile_name="scripted")
    run = await db.fetchrow("SELECT status, error, finished_at FROM runs WHERE id=%s", res["run_id"])
    assert run["status"] == "failed" and "not found" in run["error"] and run["finished_at"] is not None
    ev = await db.fetchrow("SELECT payload FROM run_events WHERE run_id=%s AND stage='run' AND kind='status'", res["run_id"])
    assert ev["payload"]["state"] == "failed"
