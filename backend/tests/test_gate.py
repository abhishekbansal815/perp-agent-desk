"""C3: a unit test per limit proves it rejects. The gate is a pure function: no DB, no LLM."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from desk.config import network_profile
from desk.risk.gate import GateContext, OrderRequest, evaluate

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
LIMITS = network_profile("paper").limits          # max order 2000, position 3000, exposure 6000, lev 5, loss 300, band 100bps, stale 120s


def req(**kw) -> OrderRequest:
    base = dict(network="paper", symbol="BTC", side="buy", size=0.01, order_type="limit", price=100_000.0, leverage=2,
                reduce_only=False, stop_loss=99_000.0)
    base.update(kw)
    return OrderRequest(**base)


def ctx(**kw) -> GateContext:
    base = dict(mark=100_000.0, mark_ts=NOW - timedelta(seconds=5), now=NOW, position_size=0.0, total_exposure_usd=0.0,
                daily_realized_pnl_usd=0.0, killed=False, trading_unlocked=True)
    base.update(kw)
    return GateContext(**base)


def failed(r) -> set[str]:
    return {c.name for c in r.checks if not c.passed}


def test_good_order_passes():
    r = evaluate(req(), ctx(), LIMITS)
    assert r.passed, r.reasons


@pytest.mark.parametrize("order,context,limit", [
    (req(symbol="DOGE"), ctx(), "symbol_allowlist"),
    (req(size=0.03), ctx(), "max_order_notional"),                                   # $3,000 > $2,000
    (req(size=0.015), ctx(position_size=0.02), "max_position"),                      # 0.035 BTC = $3,500 > $3,000
    (req(size=0.015), ctx(total_exposure_usd=5000), "max_total_exposure"),           # 5,000 + 1,500 > 6,000
    (req(leverage=10), ctx(), "max_leverage"),
    (req(), ctx(daily_realized_pnl_usd=-350), "max_daily_loss"),
    (req(price=102_000.0, stop_loss=101_000.0), ctx(), "price_band"),                # 200 bps from mark
    (req(), ctx(mark_ts=NOW - timedelta(seconds=600)), "stale_data"),
    (req(stop_loss=None), ctx(), "mandatory_stop"),
    (req(stop_loss=101_000.0), ctx(), "mandatory_stop"),                             # stop on the wrong side
    (req(), ctx(killed=True), "kill_switch"),
    (req(), ctx(trading_unlocked=False), "network_unlocked"),
    (req(side="buy", reduce_only=True, order_type="market", price=None, stop_loss=None), ctx(position_size=0.01),
     "reduce_only_reduces"),                                                         # buying more is not reducing a long
    (req(), ctx(mark=None, mark_ts=None), "market_data"),
])
def test_each_limit_rejects(order, context, limit):
    r = evaluate(order, context, LIMITS)
    assert not r.passed
    assert limit in failed(r), r.reasons


def test_reduce_only_allowed_while_killed_and_locked():
    r = evaluate(req(side="sell", reduce_only=True, order_type="market", price=None, stop_loss=None),
                 ctx(killed=True, trading_unlocked=False, position_size=0.01), LIMITS)
    assert r.passed, r.reasons


def test_mainnet_limits_are_tighter():
    m, p = network_profile("mainnet").limits, network_profile("paper").limits
    assert m.max_order_notional_usd < p.max_order_notional_usd and m.max_leverage < p.max_leverage
    r = evaluate(replace(req(), network="mainnet"), ctx(), m)
    assert "max_order_notional" in failed(r)
