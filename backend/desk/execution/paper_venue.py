"""Paper venue: a simulated exchange that fills against live (or recorded) marks. Needs no keys.

It keeps its OWN book (paper_venue_* tables), separate from the desk's orders/positions,
so restart reconciliation is a real comparison of two records.

Fill model (simple, stated in DECISIONS.md):
  market        -> fills immediately at mark +/- SLIPPAGE_BPS
  limit         -> fills at the limit price if marketable vs mark, otherwise rests; `tick()` re-checks
  stop / tp     -> rest as reduce-only trigger orders; `tick()` fills them at mark once the trigger is crossed
  fees          -> FEE_BPS of notional on every fill
"""
from __future__ import annotations

import itertools
import time
from datetime import datetime, timezone
from decimal import Decimal

from desk import db
from desk.config import NetworkProfile
from desk.execution.venue import Ack, MarketRules, Venue, VenueOrder, VenuePosition

SLIPPAGE_BPS = Decimal("2")
FEE_BPS = Decimal("4")
_ids = itertools.count(int(time.time()))

RULES = {"BTC": MarketRules(5, 1, Decimal("0.00020"), Decimal("10")),
         "ETH": MarketRules(4, 2, Decimal("0.0050"), Decimal("10")),
         "SOL": MarketRules(3, 3, Decimal("0.050"), Decimal("10"))}


class PaperVenue(Venue):
    def __init__(self, profile: NetworkProfile, mark_override: dict[str, float] | None = None):
        self.network = "paper"
        self.profile = profile
        self.mark_override = mark_override or {}        # tests / recorded marks

    async def rules(self, symbol: str) -> MarketRules:
        return RULES.get(symbol, MarketRules(4, 2, Decimal("0.001"), Decimal("10")))

    async def mark(self, symbol: str) -> tuple[float, datetime]:
        if symbol in self.mark_override:
            return self.mark_override[symbol], datetime.now(timezone.utc)
        from desk.data.live_feed import LATEST
        live = LATEST.get(symbol)
        if live and (datetime.now(timezone.utc) - live["ts"]).total_seconds() < 10:
            return float(live["mark_price"]), live["ts"]
        r = await db.fetchrow("SELECT mark_price, ts FROM market_snapshots WHERE symbol=%s ORDER BY ts DESC LIMIT 1", symbol)
        if not r:
            raise RuntimeError(f"paper venue has no mark for {symbol}")
        return float(r["mark_price"]), r["ts"]

    async def _pos(self, c, symbol: str) -> tuple[Decimal, Decimal | None]:
        cur = await c.execute("SELECT size, entry_price FROM paper_venue_positions WHERE symbol=%s FOR UPDATE", (symbol,))
        r = await cur.fetchone()
        return (r["size"], r["entry_price"]) if r else (Decimal(0), None)

    async def _fill(self, c, o: dict, price: Decimal) -> Decimal:
        size_pos, entry = await self._pos(c, o["symbol"])
        signed = o["size"] - o["filled"]
        signed = signed if o["side"] == "buy" else -signed
        if o["reduce_only"]:
            if size_pos == 0 or (size_pos > 0) == (signed > 0):
                await c.execute("UPDATE paper_venue_orders SET status='cancelled' WHERE client_order_id=%s", (o["client_order_id"],))
                return Decimal(0)
            if abs(signed) > abs(size_pos):
                signed = -size_pos                     # never flip on a reduce-only order
        new = size_pos + signed
        if size_pos == 0 or (size_pos > 0) == (signed > 0):
            entry = ((abs(size_pos) * (entry or 0)) + abs(signed) * price) / abs(new)
        elif new == 0:
            entry = None
        elif (new > 0) != (size_pos > 0):
            entry = price                               # flipped: remainder opened at fill price
        await c.execute("INSERT INTO paper_venue_positions (symbol, size, entry_price) VALUES (%s,%s,%s) "
                        "ON CONFLICT (symbol) DO UPDATE SET size=EXCLUDED.size, entry_price=EXCLUDED.entry_price",
                        (o["symbol"], new, entry))
        fee = abs(signed) * price * FEE_BPS / 10000
        await c.execute("INSERT INTO paper_venue_fills (client_order_id, symbol, side, price, size, fee) VALUES (%s,%s,%s,%s,%s,%s)",
                        (o["client_order_id"], o["symbol"], o["side"], price, abs(signed), fee))
        await c.execute("UPDATE paper_venue_orders SET filled=filled+%s, status='filled' WHERE client_order_id=%s",
                        (abs(signed), o["client_order_id"]))
        return abs(signed)

    def _marketable(self, o: dict, mark: Decimal) -> Decimal | None:
        if o["order_type"] == "market":
            slip = mark * SLIPPAGE_BPS / 10000
            return mark + slip if o["side"] == "buy" else mark - slip
        if o["order_type"] == "limit":
            if (o["side"] == "buy" and o["price"] >= mark) or (o["side"] == "sell" and o["price"] <= mark):
                return min(o["price"], mark) if o["side"] == "buy" else max(o["price"], mark)
            return None
        trig = o["trigger_price"]
        if o["order_type"] == "stop_market":
            hit = (o["side"] == "sell" and mark <= trig) or (o["side"] == "buy" and mark >= trig)
        else:  # take_profit_market
            hit = (o["side"] == "sell" and mark >= trig) or (o["side"] == "buy" and mark <= trig)
        return mark if hit else None

    async def place(self, order: VenueOrder) -> Ack:
        existing = await self.find_by_client_id(order.symbol, order.client_order_id)
        if existing:
            return existing                             # same client id => same order, never a second one
        mark, _ = await self.mark(order.symbol)
        vid = f"P{next(_ids)}"
        async with db.tx() as c:
            await c.execute(
                "INSERT INTO paper_venue_orders (client_order_id, venue_order_id, symbol, side, order_type, size, price, "
                "trigger_price, reduce_only, status) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'open')",
                (order.client_order_id, vid, order.symbol, order.side, order.order_type, order.size, order.price,
                 order.trigger_price, order.reduce_only))
            cur = await c.execute("SELECT * FROM paper_venue_orders WHERE client_order_id=%s", (order.client_order_id,))
            o = await cur.fetchone()
            px = self._marketable(o, Decimal(str(mark)))
            if px is not None:
                if order.time_in_force == "post_only" and order.order_type == "limit":
                    await c.execute("UPDATE paper_venue_orders SET status='rejected' WHERE client_order_id=%s",
                                    (order.client_order_id,))
                    return Ack(vid, "rejected", reason="post-only order would take liquidity")
                filled = await self._fill(c, o, px)
                if filled > 0:
                    return Ack(vid, "filled", filled, px)
            elif order.time_in_force == "ioc":
                await c.execute("UPDATE paper_venue_orders SET status='cancelled' WHERE client_order_id=%s",
                                (order.client_order_id,))
                return Ack(vid, "rejected", reason="IOC not marketable")
        st = await db.fetchrow("SELECT status FROM paper_venue_orders WHERE client_order_id=%s", order.client_order_id)
        return Ack(vid, "open" if st["status"] == "open" else st["status"])

    async def tick(self) -> int:
        """Re-check resting orders against the latest marks. Called by the desk's sync loop."""
        opens = await db.fetch("SELECT * FROM paper_venue_orders WHERE status='open' ORDER BY created_at")
        n = 0
        for o in opens:
            mark, _ = await self.mark(o["symbol"])
            px = self._marketable(o, Decimal(str(mark)))
            if px is not None:
                async with db.tx() as c:
                    n += 1 if await self._fill(c, o, px) > 0 else 0
        return n

    async def find_by_client_id(self, symbol: str, client_order_id: int) -> Ack | None:
        r = await db.fetchrow("SELECT * FROM paper_venue_orders WHERE client_order_id=%s", client_order_id)
        if not r:
            return None
        f = await db.fetchrow("SELECT COALESCE(sum(size),0) AS s, CASE WHEN sum(size)>0 THEN sum(price*size)/sum(size) END AS p "
                              "FROM paper_venue_fills WHERE client_order_id=%s", client_order_id)
        return Ack(r["venue_order_id"], r["status"], f["s"], f["p"])

    async def cancel(self, symbol: str, client_order_id: int, venue_order_id: str | None) -> bool:
        return await db.execute("UPDATE paper_venue_orders SET status='cancelled' WHERE client_order_id=%s AND status='open'",
                                client_order_id) > 0

    async def cancel_all(self) -> int:
        return await db.execute("UPDATE paper_venue_orders SET status='cancelled' WHERE status='open'")

    async def positions(self) -> list[VenuePosition]:
        rows = await db.fetch("SELECT * FROM paper_venue_positions WHERE size <> 0")
        out = []
        for r in rows:
            mark, _ = await self.mark(r["symbol"])
            upnl = (Decimal(str(mark)) - r["entry_price"]) * r["size"]
            # isolated-style liquidation estimate at max leverage (paper only; informational)
            lev = Decimal(str(self.profile.limits.max_leverage))
            liq = r["entry_price"] * (1 - Decimal(1) / lev) if r["size"] > 0 else r["entry_price"] * (1 + Decimal(1) / lev)
            out.append(VenuePosition(r["symbol"], r["size"], r["entry_price"], liq, upnl, Decimal(0)))
        return out

    async def open_orders(self) -> list[dict]:
        rows = await db.fetch("SELECT client_order_id, venue_order_id, symbol, side, order_type, size, price, trigger_price, "
                              "reduce_only FROM paper_venue_orders WHERE status='open'")
        return [dict(r) for r in rows]

    async def account(self) -> dict:
        fills = await db.fetchrow("SELECT COALESCE(sum(fee),0) AS fees FROM paper_venue_fills")
        realized = await db.fetchrow("SELECT COALESCE(sum(realized_pnl),0) AS r FROM fills WHERE network='paper'")
        upnl = sum((p.unrealized_pnl or 0) for p in await self.positions())
        equity = Decimal(str(self.profile.starting_equity_usd)) + realized["r"] - fills["fees"] + upnl
        return {"network": "paper", "equity_usd": float(equity), "unrealized_pnl_usd": float(upnl),
                "fees_paid_usd": float(fills["fees"]), "address": "paper (no keys)"}

    async def new_fills(self) -> list[dict]:
        last = await db.fetchrow("SELECT COALESCE(max(venue_trade_id::bigint), 0) AS m FROM fills WHERE network='paper'")
        rows = await db.fetch("SELECT * FROM paper_venue_fills WHERE trade_id > %s ORDER BY trade_id", last["m"])
        return [{"venue_trade_id": str(r["trade_id"]), "client_order_id": r["client_order_id"], "symbol": r["symbol"],
                 "side": r["side"], "price": r["price"], "size": r["size"], "fee": r["fee"], "ts": r["ts"]} for r in rows]
