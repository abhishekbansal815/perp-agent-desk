"""Score every past decision after a fixed horizon (default 24h), fees and funding included.

For an approved/resized trade with notional N, side s (+1 long, -1 short), entry E and the
mark H hours later X:
    gross   = N * s * (X / E - 1)
    fees    = N * fee_rate * 2                      (in and out; FEE_RATE is a conservative assumption)
    funding = - s * N * sum(hourly funding rates in the window)   (longs PAY when funding is positive)
    net     = gross - fees + funding

no_trade and reject score net = 0; for a reject we keep the counterfactual gross so the PM can
see whether rejecting was right ("missed PnL").
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from desk import db
from desk.config import settings

logger = logging.getLogger(__name__)
FEE_RATE = 0.0004          # 4 bps per side; Lighter standard accounts are cheaper, so this is conservative


async def score_due(now: datetime | None = None, horizon_hours: int | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    h = horizon_hours or settings().decision_horizon_hours
    due = await db.fetch(
        "SELECT d.* FROM decisions d LEFT JOIN decision_scores s ON s.decision_id=d.id "
        "WHERE s.decision_id IS NULL AND d.created_at + make_interval(hours => %s) <= %s", h, now)
    n = 0
    for d in due:
        exit_row = await db.fetchrow(
            "SELECT close FROM candles WHERE symbol=%s AND interval='1h' AND closed_at <= %s ORDER BY ts DESC LIMIT 1",
            d["symbol"], d["created_at"] + timedelta(hours=h))
        if d["action"] == "no_trade" or not d["intent"]:
            await _insert(d["id"], h, None, 0, 0, 0, 0)
            n += 1
            continue
        if not exit_row:
            continue                                  # data not there yet; try again later
        intent = d["intent"]
        notional = float(intent["notional_usd"])
        side = 1 if intent["side"] == "long" else -1
        entry = float(intent.get("limit_price") or intent["mark_at_intent"])
        exit_ = float(exit_row["close"])
        gross = notional * side * (exit_ / entry - 1)
        fr = await db.fetchrow("SELECT COALESCE(sum(rate),0) AS s FROM funding_rates WHERE symbol=%s AND ts > %s AND ts <= %s",
                               d["symbol"], d["created_at"], d["created_at"] + timedelta(hours=h))
        funding = -side * notional * float(fr["s"])
        fees = notional * FEE_RATE * 2
        if d["action"] == "reject":
            await _insert(d["id"], h, exit_, gross, 0, 0, 0)      # counterfactual gross, zero realised
        else:
            await _insert(d["id"], h, exit_, gross, fees, funding, gross - fees + funding)
        n += 1
    return n


async def _insert(decision_id, h, exit_mark, gross, fees, funding, net) -> None:
    await db.execute(
        "INSERT INTO decision_scores (decision_id, horizon_hours, exit_mark, gross_pnl_usd, fees_usd, funding_usd, net_pnl_usd) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING", decision_id, h, exit_mark, gross, fees, funding, net)
