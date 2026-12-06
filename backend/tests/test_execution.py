"""C4 on the paper venue: state machine, rounding, idempotent retries, stops on the venue,
kill switch, approval flow, restart reconciliation and the mainnet lock."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from desk import db
from desk.config import network_profile
from desk.execution import oms
from desk.execution.paper_venue import PaperVenue
from desk.execution.reconcile import reconcile
from desk.execution.rounding import VenueRuleError, check_min_notional, round_price, round_size
from desk.execution.state import IllegalTransition, transition
from desk.execution.venue import VenueTimeout
from desk.risk import control


@pytest.fixture
async def paper():
    v = PaperVenue(network_profile("paper"), mark_override={"BTC": 100_000.0, "ETH": 3_000.0})
    oms.set_venue("paper", v)
    await control.set_mode("paper", "auto", actor="test")
    yield v
    oms._venues.clear()


def intent(**kw):
    base = {"symbol": "BTC", "side": "long", "notional_usd": 1000.0, "order_type": "market", "limit_price": None,
            "leverage": 2, "stop_loss": 98_000.0, "take_profit": 104_000.0, "time_in_force": "ioc",
            "mark_at_intent": 100_000.0}
    base.update(kw)
    return base


# ---- rounding ---------------------------------------------------------------------------
def test_rounding_is_always_in_the_safe_direction():
    assert round_size(0.0123456, 4) == Decimal("0.0123")                      # never more than intended
    assert round_price(100.019, 2, "buy") == Decimal("100.01")                # buyer never pays more
    assert round_price(100.011, 2, "sell") == Decimal("100.02")               # seller never sells cheaper
    assert round_price(97.987, 2, "sell", kind="trigger") == Decimal("97.99")  # long's stop moves closer, not further
    with pytest.raises(VenueRuleError):
        check_min_notional(Decimal("0.0001"), Decimal("100"), Decimal("0.001"), Decimal("10"))


# ---- state machine ----------------------------------------------------------------------
async def test_state_machine_rejects_illegal_transitions(paper):
    oid = await oms.create_order(network="paper", symbol="BTC", side="buy", size=Decimal("0.001"), order_type="market",
                                 price=None)
    with pytest.raises(IllegalTransition):
        await transition(oid, "filled")                                        # intent -> filled is not allowed
    await transition(oid, "checked")
    await transition(oid, "cancelled")
    with pytest.raises(IllegalTransition):
        await transition(oid, "submitted")                                     # terminal
    hist = await db.fetch("SELECT from_state, to_state FROM order_events WHERE order_id=%s ORDER BY id", oid)
    assert [(h["from_state"], h["to_state"]) for h in hist] == [(None, "intent"), ("intent", "checked"), ("checked", "cancelled")]


# ---- full paper lifecycle ---------------------------------------------------------------
async def test_auto_mode_opens_position_with_stop_resting_on_venue(paper):
    res = await oms.create_from_intent(intent(), network="paper", decision_id=None)
    assert res["result"]["state"] == "filled"
    await oms.sync("paper")
    pos = await db.fetchrow("SELECT size FROM positions WHERE network='paper' AND symbol='BTC'")
    assert pos["size"] == Decimal("0.01000")
    venue_stop = [o for o in await paper.open_orders() if o["order_type"] == "stop_market"]
    assert len(venue_stop) == 1 and venue_stop[0]["reduce_only"] is True      # the stop lives ON the venue
    entry = await db.fetchrow("SELECT latency_ms FROM orders WHERE id=%s", res["entry"])
    assert entry["latency_ms"] is not None


async def test_stop_waits_for_a_resting_limit_entry_instead_of_being_cancelled(paper):
    # Regression (first testnet trade): a limit entry rested unfilled, the position was "flat", and the next sync
    # tick cancelled its stop and take-profit, so a later fill would have been unprotected.
    res = await oms.create_from_intent(intent(order_type="limit", limit_price=99_500.0, time_in_force="gtc"),
                                       network="paper", decision_id=None)
    await oms.sync("paper")
    kids = await db.fetch("SELECT state FROM orders WHERE parent_id=%s", res["entry"])
    assert kids and all(k["state"] == "intent" for k in kids)                  # still waiting, not cancelled
    paper.mark_override["BTC"] = 99_400.0                                      # price comes down to the limit
    await oms.sync("paper")
    await oms.sync("paper")
    venue_stop = [o for o in await paper.open_orders() if o["order_type"] == "stop_market"]
    assert len(venue_stop) == 1                                                # now protected on the venue


async def test_stop_triggers_on_the_venue(paper):
    await oms.create_from_intent(intent(), network="paper", decision_id=None)
    await oms.sync("paper")
    paper.mark_override["BTC"] = 97_000.0                                      # price falls through the stop
    await oms.sync("paper")
    pos = await db.fetchrow("SELECT size, realized_pnl FROM positions WHERE network='paper' AND symbol='BTC'")
    assert pos["size"] == 0 and pos["realized_pnl"] < 0
    tp = await db.fetchrow("SELECT state FROM orders WHERE order_type='take_profit_market'")
    assert tp["state"] == "cancelled"                                          # OCO: TP cancelled once flat


async def test_partial_close_and_kill_switch(paper):
    await oms.create_from_intent(intent(), network="paper", decision_id=None)
    await oms.sync("paper")
    r = await oms.place_reduce("paper", "BTC", 0.5, actor="test")
    assert r["state"] == "filled"
    assert (await db.fetchrow("SELECT size FROM positions WHERE symbol='BTC'"))["size"] == Decimal("0.00500")
    k = await control.kill("paper", actor="test", flatten=True)
    assert k["killed"] and (await paper.open_orders()) == []
    assert (await db.fetchrow("SELECT size FROM positions WHERE symbol='BTC'"))["size"] == 0
    blocked = await oms.create_from_intent(intent(), network="paper", decision_id=None)
    assert blocked["result"]["state"] == "rejected"                            # killed: new orders blocked
    await control.rearm("paper", actor="test")
    again = await oms.create_from_intent(intent(), network="paper", decision_id=None)
    assert again["result"]["state"] == "filled"


async def test_gate_rejection_is_audited_and_nothing_reaches_venue(paper):
    res = await oms.create_from_intent(intent(notional_usd=5000.0), network="paper", decision_id=None)
    assert res["result"]["state"] == "rejected"
    assert await paper.open_orders() == [] and await db.fetch("SELECT 1 FROM paper_venue_orders") == []
    a = await db.fetchrow("SELECT event, detail FROM audit_log WHERE event='gate_reject'")
    assert a and "max_order_notional" in str(a["detail"])
    with pytest.raises(Exception):
        await db.execute("UPDATE audit_log SET event='x'")                     # append-only


async def test_approval_mode_waits_for_a_person(paper):
    await control.set_mode("paper", "approval", actor="test")
    res = await oms.create_from_intent(intent(), network="paper", decision_id=None)
    assert res["approval"] == "pending" and res["gate_preview"]["passed"]
    assert await db.fetch("SELECT 1 FROM paper_venue_orders") == []            # nothing sent yet
    out = await oms.approve(res["entry"], actor="ui", size=Decimal("0.005"))   # trader edits the size down
    assert out["state"] == "filled"
    assert (await db.fetchrow("SELECT size FROM positions WHERE symbol='BTC'"))["size"] == Decimal("0.00500")


async def test_stale_approval_ticket_expires_instead_of_being_approved(paper):
    # Regression (first real run): a ticket sat for hours while BTC moved 4%; it could never pass price_band
    # and only cluttered Approvals. Tickets now expire after 15 minutes and nothing reaches the venue.
    await control.set_mode("paper", "approval", actor="test")
    res = await oms.create_from_intent(intent(), network="paper", decision_id=None)
    await db.execute("UPDATE orders SET created_at = now() - interval '16 minutes' WHERE id=%s", res["entry"])
    with pytest.raises(ValueError, match="expired"):
        await oms.approve(res["entry"], actor="ui")
    o = await db.fetchrow("SELECT approval, state FROM orders WHERE id=%s", res["entry"])
    assert o["approval"] == "rejected" and o["state"] == "cancelled"
    assert await db.fetch("SELECT 1 FROM paper_venue_orders") == []


async def test_approve_at_market_fills_now_and_stays_gated(paper):
    await control.set_mode("paper", "approval", actor="test")
    res = await oms.create_from_intent(intent(order_type="limit", limit_price=99_950.0, time_in_force="gtc"),
                                       network="paper", decision_id=None)
    out = await oms.approve(res["entry"], actor="ui", as_market=True)
    assert out["state"] == "filled"
    o = await db.fetchrow("SELECT order_type, gate_checks FROM orders WHERE id=%s", res["entry"])
    assert o["order_type"] == "market" and o["gate_checks"]["passed"]
    assert (await db.fetchrow("SELECT size FROM positions WHERE symbol='BTC'"))["size"] > 0


async def test_testnet_intent_is_rebased_onto_the_venues_own_prices():
    # Agents read mainnet data; testnet trades at its own price. Without the rebase every testnet ticket failed
    # price_band. The trade keeps its shape: same % distance to entry, stop and take-profit.
    v = PaperVenue(network_profile("testnet"), mark_override={"BTC": 50_000.0})
    oms.set_venue("testnet", v)
    try:
        await control.set_mode("testnet", "approval", actor="test")
        res = await oms.create_from_intent(intent(order_type="limit", limit_price=99_900.0), network="testnet", decision_id=None)
        o = await db.fetchrow("SELECT price FROM orders WHERE id=%s", res["entry"])
        stop = await db.fetchrow("SELECT trigger_price FROM orders WHERE parent_id=%s AND order_type='stop_market'", res["entry"])
        assert abs(float(o["price"]) - 49_950) < 1 and abs(float(stop["trigger_price"]) - 49_000) < 1
        assert {c["name"]: c["passed"] for c in res["gate_preview"]["checks"]}["price_band"]
    finally:
        oms._venues.clear()


# ---- idempotency ------------------------------------------------------------------------
class TimeoutAfterSend(PaperVenue):
    """Simulates the worst case: the order reaches the venue but the response is lost."""
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.place_calls = 0

    async def place(self, order):
        self.place_calls += 1
        if self.place_calls == 1:
            await super().place(order)
            raise VenueTimeout("response lost")
        return await super().place(order)


async def test_retry_after_timeout_never_creates_a_second_order():
    v = TimeoutAfterSend(network_profile("paper"), mark_override={"BTC": 100_000.0})
    oms.set_venue("paper", v)
    await control.set_mode("paper", "auto", actor="test")
    res = await oms.create_from_intent(intent(), network="paper", decision_id=None)
    assert res["result"]["state"] == "filled"
    rows = await db.fetch("SELECT client_order_id FROM paper_venue_orders WHERE order_type='market'")
    assert len(rows) == 1                                                       # exactly one order on the venue
    oms._venues.clear()


# ---- restart reconciliation -------------------------------------------------------------
async def test_restart_mid_order_reconciles_and_reports(paper):
    # crash 1: we persisted "submitted" but died before the venue got it
    lost = await oms.create_order(network="paper", symbol="BTC", side="buy", size=Decimal("0.001"), order_type="market", price=None)
    await transition(lost, "checked")
    await transition(lost, "submitted")
    # crash 2: the venue has a position our local book does not know about
    await db.execute("INSERT INTO paper_venue_positions (symbol, size, entry_price) VALUES ('ETH', 0.5, 3000)")
    rep = await reconcile("paper")
    assert (await db.fetchrow("SELECT state FROM orders WHERE id=%s", lost))["state"] == "expired"
    mism = [d for d in rep["diffs"] if d["type"] == "position_mismatch"]
    assert mism and mism[0]["symbol"] == "ETH" and not rep["ok"]
    local = await db.fetchrow("SELECT size FROM positions WHERE network='paper' AND symbol='ETH'")
    assert local is None                                                        # reported, NOT silently overwritten
    assert await db.fetchrow("SELECT 1 FROM reconciliations WHERE ok=false")


# ---- mainnet lock -----------------------------------------------------------------------
async def test_mainnet_starts_locked_and_refuses_to_trade():
    v = PaperVenue(network_profile("paper"), mark_override={"BTC": 100_000.0})
    v.network = "mainnet"
    oms.set_venue("mainnet", v)
    st = await control.state("mainnet")
    assert st["trading_unlocked"] is False and st["mode"] == "approval"
    res = await oms.create_from_intent(intent(notional_usd=40.0, symbol="BTC"), network="mainnet", decision_id=None)
    assert res["approval"] == "pending"                                         # mainnet is forced to approval mode
    out = await oms.approve(res["entry"], actor="ui")
    assert out["state"] == "rejected" and any("network_unlocked" in r for r in out["reasons"])
    with pytest.raises(PermissionError):
        await control.set_mode("mainnet", "auto", actor="ui")
    with pytest.raises(PermissionError):
        await control.unlock_mainnet(actor="x", confirm="yes")
    oms._venues.clear()
