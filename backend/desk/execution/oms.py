"""Order management system: the ONLY code path that sends orders to a venue.

Flow for every order (pipeline, UI, chat, CLI alike):
  1. create  -> row in `orders` with state=intent and a fresh client_order_id (persisted BEFORE sending)
  2. gate    -> risk gate with the TARGET network's mark; reject => state=rejected (+ audit + alert)
  3. send    -> state=submitted, then venue.place(); on timeout we LOOK UP the client id before any retry,
                so a retry can never create a second order
  4. ack     -> acknowledged / filled, latency = (venue ack time) - (timestamp of the mark the gate used)
  5. fills   -> `fills` rows, local position updated; when an entry fills, its stop (and take-profit)
                are placed ON THE VENUE as reduce-only trigger orders

Approval mode: step 2-5 wait until a person approves the ticket in the UI.
"""
from __future__ import annotations

import logging
import random
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from desk import db
from desk.alerts import alert
from desk.common.logging import order_id_var
from desk.execution.rounding import check_min_notional, round_price, round_size
from desk.execution.state import TERMINAL, transition
from desk.execution.venue import Ack, Venue, VenueOrder, VenueTimeout, build_venue
from desk.risk.gate import OrderRequest, audit, check_order

logger = logging.getLogger(__name__)
_venues: dict[str, Venue] = {}


def venue_for(network: str) -> Venue:
    if network not in _venues:
        _venues[network] = build_venue(network)
    return _venues[network]


def set_venue(network: str, venue: Venue) -> None:       # tests inject a venue
    _venues[network] = venue


def new_client_order_id() -> int:
    # 48-bit integer: milliseconds since epoch (high bits) + random (low bits). Unique, sortable, fits Lighter.
    ms = int(datetime.now(timezone.utc).timestamp() * 1000) & ((1 << 40) - 1)
    return (ms << 8) | random.randint(0, 255)


async def desk_mode(network: str) -> str:
    r = await db.fetchrow("SELECT mode FROM desk_state WHERE network=%s", network)
    from desk.config import network_profile
    forced = network_profile(network).forced_mode
    return forced or (r["mode"] if r else "approval")


# ---------------------------------------------------------------------------------------------
async def create_order(*, network: str, symbol: str, side: str, size: Decimal, order_type: str, price: Decimal | None,
                       trigger_price: Decimal | None = None, reduce_only: bool = False, time_in_force: str = "gtc",
                       leverage: float = 1, decision_id: str | None = None, parent_id: str | None = None,
                       actor: str = "system", approval: str = "auto") -> str:
    oid = str(uuid.uuid4())
    await db.execute(
        "INSERT INTO orders (id, client_order_id, network, decision_id, parent_id, symbol, side, order_type, size, price, "
        "trigger_price, reduce_only, time_in_force, leverage, state, approval, actor) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'intent',%s,%s)",
        oid, new_client_order_id(), network, decision_id, parent_id, symbol, side, order_type, size, price, trigger_price,
        reduce_only, time_in_force, leverage, approval, actor)
    await db.execute("INSERT INTO order_events (order_id, from_state, to_state, detail) VALUES (%s,NULL,'intent',%s)",
                     oid, db.J({"actor": actor}))
    return oid


async def _rebase_to_venue(intent: dict, network: str, venue) -> dict:
    """Agents analyse one market (mainnet data); testnet has its own, different prices. When the venue is not the
    market-data source, entry / stop / take-profit are moved by the same ratio onto the venue's own mark, so the
    trade keeps its shape (same % distances) and the price band compares like with like."""
    from desk.config import network_profile
    prof = network_profile(network)
    if not prof.venue_url or prof.venue_url.rstrip("/") == prof.market_data_url.rstrip("/") or not intent.get("mark_at_intent"):
        return intent
    venue_mark, _ = await venue.mark(intent["symbol"])
    ratio = float(venue_mark) / float(intent["mark_at_intent"])
    if abs(ratio - 1) < 0.0005:
        return intent
    out = dict(intent)
    for k in ("limit_price", "stop_loss", "take_profit"):
        if out.get(k):
            out[k] = float(out[k]) * ratio
    out["mark_at_intent"] = float(venue_mark)
    logger.info("rebased intent onto %s mark: %.6f x (data mark %s, venue mark %s)", network, ratio,
                intent["mark_at_intent"], venue_mark)
    return out


async def create_from_intent(intent: dict, *, network: str, decision_id: str | None, actor: str = "pipeline") -> dict:
    """Turn an approved OrderIntent into an entry order + child stop / take-profit (not yet sent)."""
    venue = venue_for(network)
    rules = await venue.rules(intent["symbol"])
    intent = await _rebase_to_venue(intent, network, venue)
    side = "buy" if intent["side"] == "long" else "sell"
    exit_side = "sell" if side == "buy" else "buy"
    ref = Decimal(str(intent.get("limit_price") or intent["mark_at_intent"]))
    size = round_size(Decimal(str(intent["notional_usd"])) / ref, rules.size_decimals)
    price = round_price(intent["limit_price"], rules.price_decimals, side) if intent["order_type"] == "limit" else None
    check_min_notional(size, ref, rules.min_base, rules.min_quote)
    stop = round_price(intent["stop_loss"], rules.price_decimals, exit_side, kind="trigger") if intent.get("stop_loss") else None
    tp = round_price(intent["take_profit"], rules.price_decimals, exit_side, kind="limit") if intent.get("take_profit") else None
    mode = await desk_mode(network)
    approval = "pending" if mode == "approval" else "auto"
    entry = await create_order(network=network, symbol=intent["symbol"], side=side, size=size, order_type=intent["order_type"],
                               price=price, time_in_force=intent.get("time_in_force", "gtc"), leverage=intent["leverage"],
                               decision_id=decision_id, actor=actor, approval=approval)
    children = []
    if stop is not None:
        children.append(await create_order(network=network, symbol=intent["symbol"], side=exit_side, size=size,
                                           order_type="stop_market", price=None, trigger_price=stop, reduce_only=True,
                                           decision_id=decision_id, parent_id=entry, actor=actor, approval="auto"))
    if tp is not None:
        children.append(await create_order(network=network, symbol=intent["symbol"], side=exit_side, size=size,
                                           order_type="take_profit_market", price=None, trigger_price=tp, reduce_only=True,
                                           decision_id=decision_id, parent_id=entry, actor=actor, approval="auto"))
    preview = await preview_gate(entry)
    if approval == "pending":
        await alert(f"approval needed: {side} {size} {intent['symbol']} ({'pass' if preview['passed'] else 'WOULD FAIL'} gate)",
                    kind="approval", network=network)
        return {"entry": entry, "children": children, "approval": "pending", "gate_preview": preview}
    result = await submit(entry, actor=actor)
    return {"entry": entry, "children": children, "approval": "auto", "result": result}


async def _request(o: dict) -> OrderRequest:
    stop = None
    if not o["reduce_only"]:
        child = await db.fetchrow("SELECT trigger_price FROM orders WHERE parent_id=%s AND order_type='stop_market' LIMIT 1", o["id"])
        stop = float(child["trigger_price"]) if child else None
    return OrderRequest(network=o["network"], symbol=o["symbol"], side=o["side"], size=float(o["size"]),
                        order_type=o["order_type"], price=float(o["price"]) if o["price"] is not None else None,
                        leverage=float(o["leverage"] or 1), reduce_only=o["reduce_only"], stop_loss=stop,
                        trigger_price=float(o["trigger_price"]) if o["trigger_price"] is not None else None)


async def preview_gate(order_id: str) -> dict:
    """Run the gate without sending (for the approval ticket). Not audited as a decision."""
    from desk.config import network_profile
    from desk.risk.gate import evaluate, gate_context
    o = await db.fetchrow("SELECT * FROM orders WHERE id=%s", order_id)
    venue = venue_for(o["network"])
    try:
        mark, mark_ts = await venue.mark(o["symbol"])
    except Exception:  # noqa: BLE001
        mark, mark_ts = None, None
    req = await _request(o)
    res = evaluate(req, await gate_context(o["network"], o["symbol"], mark, mark_ts), network_profile(o["network"]).limits)
    await db.execute("UPDATE orders SET gate_checks=%s WHERE id=%s", db.J(res.as_dict()), order_id)
    return res.as_dict()


APPROVAL_TTL_MINUTES = 15


async def expire_stale_tickets(network: str, ttl_minutes: int = APPROVAL_TTL_MINUTES) -> int:
    """An approval ticket is a decision taken on market data from when the run happened. After the TTL that
    data is stale (first real run: BTC moved 2.7-4.4% while a ticket sat there), so the ticket is cancelled and
    the trader runs a fresh analysis instead of approving an old price."""
    rows_ = await db.fetch("SELECT id FROM orders WHERE network=%s AND approval='pending' AND state='intent' "
                           "AND parent_id IS NULL AND created_at < now() - make_interval(mins => %s)", network, ttl_minutes)
    for r in rows_:
        await reject_ticket(str(r["id"]), actor="system",
                            reason=f"expired: older than {ttl_minutes} min, analysis is stale; run a new one")
    return len(rows_)


async def approve(order_id: str, *, actor: str, size: Decimal | None = None, as_market: bool = False) -> dict:
    o = await db.fetchrow("SELECT * FROM orders WHERE id=%s", order_id)
    if o is not None:
        await expire_stale_tickets(o["network"])
        o = await db.fetchrow("SELECT * FROM orders WHERE id=%s", order_id)
    if o is None or o["approval"] != "pending" or o["state"] != "intent":
        raise ValueError("order is not awaiting approval (it may have expired: tickets live 15 minutes)")
    if size is not None:
        rules = await venue_for(o["network"]).rules(o["symbol"])
        size = round_size(size, rules.size_decimals)
        if size <= 0 or size > o["size"]:
            raise ValueError("edited size must be positive and not larger than the proposed size")
        await db.execute("UPDATE orders SET size=%s WHERE id=%s OR parent_id=%s", size, order_id, order_id)
    if as_market and o["order_type"] == "limit":
        # The trader accepts the current price instead of waiting for the limit. Still gated (price band vs mark,
        # stop, limits) and the venue order carries a worst-price bound.
        await db.execute("UPDATE orders SET order_type='market', price=NULL, time_in_force='ioc' WHERE id=%s", order_id)
    await db.execute("UPDATE orders SET approval='approved' WHERE id=%s", order_id)
    await audit(o["network"], actor, "approve", order_id, {"size": str(size or o["size"]), "as_market": as_market})
    return await submit(order_id, actor=actor)


async def reject_ticket(order_id: str, *, actor: str, reason: str = "rejected by trader") -> None:
    o = await db.fetchrow("SELECT * FROM orders WHERE id=%s", order_id)
    if o is None or o["approval"] != "pending":
        raise ValueError("order is not awaiting approval")
    await db.execute("UPDATE orders SET approval='rejected' WHERE id=%s", order_id)
    for row in await db.fetch("SELECT id FROM orders WHERE id=%s OR parent_id=%s", order_id, order_id):
        await transition(str(row["id"]), "cancelled", {"reason": reason, "actor": actor})
    await audit(o["network"], actor, "reject_ticket", order_id, {"reason": reason})


async def submit(order_id: str, *, actor: str) -> dict:
    """Gate, then send. Safe to call twice: terminal or already-submitted orders are not resent."""
    order_id_var.set(order_id)
    o = await db.fetchrow("SELECT * FROM orders WHERE id=%s", order_id)
    if o["state"] in TERMINAL or o["state"] in ("submitted", "acknowledged", "partially_filled"):
        return {"state": o["state"], "note": "already processed"}
    venue = venue_for(o["network"])
    try:
        mark, mark_ts = await venue.mark(o["symbol"])
    except Exception as e:  # noqa: BLE001
        mark, mark_ts = None, None
        logger.warning("no mark for gate: %s", e)
    req = await _request(o)
    res = await check_order(req, mark, mark_ts, actor=actor, ref_id=order_id)
    await db.execute("UPDATE orders SET gate_checks=%s, data_ts=%s WHERE id=%s", db.J(res.as_dict()), mark_ts, order_id)
    if not res.passed:
        await transition(order_id, "rejected", {"gate": res.reasons}, reject_reason="; ".join(res.reasons)[:500])
        for child in await db.fetch("SELECT id FROM orders WHERE parent_id=%s AND state='intent'", order_id):
            await transition(str(child["id"]), "cancelled", {"reason": "parent rejected by gate"})
        return {"state": "rejected", "reasons": res.reasons}
    await transition(order_id, "checked", {"gate": "pass"})
    return await _send(order_id, venue)


async def _send(order_id: str, venue: Venue) -> dict:
    o = await db.fetchrow("SELECT * FROM orders WHERE id=%s", order_id)
    vo = VenueOrder(client_order_id=int(o["client_order_id"]), symbol=o["symbol"], side=o["side"], order_type=o["order_type"],
                    size=o["size"], price=o["price"], trigger_price=o["trigger_price"], reduce_only=o["reduce_only"],
                    time_in_force=o["time_in_force"])
    await transition(order_id, "submitted", {"client_order_id": vo.client_order_id})   # persisted BEFORE the network call
    ack: Ack | None = None
    for attempt in range(3):
        try:
            ack = await venue.place(vo)
            break
        except VenueTimeout as e:
            # The order may have reached the venue. Look it up by client id BEFORE retrying.
            logger.warning("send timeout (attempt %d): %s; looking up client id %s", attempt + 1, e, vo.client_order_id)
            ack = await venue.find_by_client_id(vo.symbol, vo.client_order_id)
            if ack is not None:
                break
    if ack is None:
        await transition(order_id, "expired", {"reason": "no ack after retries; venue has no order with this client id"})
        return {"state": "expired"}
    return await apply_ack(order_id, ack)


async def apply_ack(order_id: str, ack: Ack) -> dict:
    o = await db.fetchrow("SELECT * FROM orders WHERE id=%s", order_id)
    now = datetime.now(timezone.utc)
    latency = int((now - o["data_ts"]).total_seconds() * 1000) if o["data_ts"] and o["acked_at"] is None else None
    fields = {"venue_order_id": ack.venue_order_id or o["venue_order_id"]}
    if o["acked_at"] is None and ack.status != "rejected":
        fields.update(acked_at=now, latency_ms=latency)
    if o["network"] != "paper" and ack.filled_size and ack.filled_size > (o["filled_size"] or 0):
        await _live_fill_delta(o, ack)
    if ack.status == "rejected":
        await transition(order_id, "rejected", {"venue": ack.reason}, reject_reason=(ack.reason or "")[:500], **fields)
        await alert(f"venue rejected {o['side']} {o['size']} {o['symbol']}: {ack.reason}", kind="venue_reject", network=o["network"])
        return {"state": "rejected", "reason": ack.reason}
    if ack.status in ("open",) and o["state"] == "submitted":
        await transition(order_id, "acknowledged", {}, **fields)
    elif ack.status == "partially_filled":
        await transition(order_id, "partially_filled", {}, filled_size=ack.filled_size, avg_fill_price=ack.avg_price, **fields)
    elif ack.status == "filled":
        await transition(order_id, "filled", {}, filled_size=ack.filled_size, avg_fill_price=ack.avg_price, **fields)
    elif ack.status == "cancelled" and o["state"] not in TERMINAL:
        await transition(order_id, "cancelled", {"venue": ack.reason}, **fields)
    elif fields.get("acked_at"):
        await db.execute("UPDATE orders SET acked_at=%s, latency_ms=%s WHERE id=%s", fields["acked_at"], latency, order_id)
    await sync_fills(o["network"])
    return {"state": (await db.fetchrow("SELECT state FROM orders WHERE id=%s", order_id))["state"], "latency_ms": latency}


async def _live_fill_delta(o: dict, ack: Ack) -> None:
    """Live venues: derive the new fill from the change in the order's filled size / average price.
    The trade id is order id + cumulative size, so re-reading the same state never double-counts."""
    prev_sz, prev_px = Decimal(o["filled_size"] or 0), Decimal(o["avg_fill_price"] or 0)
    new_sz, new_px = Decimal(ack.filled_size), Decimal(ack.avg_price or 0)
    delta = new_sz - prev_sz
    price = (new_px * new_sz - prev_px * prev_sz) / delta if delta > 0 else new_px
    await apply_fill(o["network"], o["symbol"], o["side"], price, delta, Decimal(0), str(o["id"]),
                     f"{ack.venue_order_id or o['client_order_id']}:{new_sz}")


async def place_reduce(network: str, symbol: str, fraction: float, *, actor: str) -> dict:
    """Reduce (or close) a position by a fraction, through the same gate. Used by chat, UI and the kill switch."""
    pos = await db.fetchrow("SELECT size FROM positions WHERE network=%s AND symbol=%s", network, symbol)
    if not pos or pos["size"] == 0:
        return {"state": "noop", "reason": f"no {symbol} position on {network}"}
    venue = venue_for(network)
    rules = await venue.rules(symbol)
    size = round_size(abs(pos["size"]) * Decimal(str(fraction)), rules.size_decimals)
    if size <= 0:
        return {"state": "noop", "reason": "reduce size rounds to zero"}
    side = "sell" if pos["size"] > 0 else "buy"
    oid = await create_order(network=network, symbol=symbol, side=side, size=size, order_type="market", price=None,
                             reduce_only=True, time_in_force="ioc", actor=actor)
    res = await submit(oid, actor=actor)
    if fraction >= 1:
        await cancel_children_if_flat(network, symbol)
    return {"order_id": oid, **res}


# ---------------------------------------------------------------------------------------------
async def apply_fill(network: str, symbol: str, side: str, price: Decimal, size: Decimal, fee: Decimal,
                     order_id: str | None, venue_trade_id: str | None, ts: datetime | None = None) -> None:
    """Record one fill and update the local position (signed size, average entry, realised PnL)."""
    async with db.tx() as c:
        cur = await c.execute("SELECT size, entry_price, realized_pnl FROM positions WHERE network=%s AND symbol=%s FOR UPDATE",
                              (network, symbol))
        p = await cur.fetchone()
        pos, entry, realized = (p["size"], p["entry_price"], p["realized_pnl"]) if p else (Decimal(0), None, Decimal(0))
        signed = size if side == "buy" else -size
        new = pos + signed
        pnl = Decimal(0)
        if pos != 0 and (pos > 0) != (signed > 0):                       # reducing (or flipping)
            closed = min(abs(signed), abs(pos))
            pnl = (price - entry) * closed * (1 if pos > 0 else -1)
            entry = entry if new != 0 and (new > 0) == (pos > 0) else (price if new != 0 else None)
        else:
            entry = ((abs(pos) * (entry or 0)) + size * price) / abs(new) if new != 0 else None
        cur = await c.execute(
            "INSERT INTO fills (order_id, network, symbol, side, price, size, fee_usd, venue_trade_id, realized_pnl, ts) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s, now())) ON CONFLICT (network, venue_trade_id) DO NOTHING",
            (order_id, network, symbol, side, price, size, fee, venue_trade_id, pnl, ts))
        if cur.rowcount == 0:
            return                                                        # already recorded (idempotent)
        await c.execute(
            "INSERT INTO positions (network, symbol, size, entry_price, realized_pnl) VALUES (%s,%s,%s,%s,%s) "
            "ON CONFLICT (network, symbol) DO UPDATE SET size=EXCLUDED.size, entry_price=EXCLUDED.entry_price, "
            "realized_pnl=positions.realized_pnl + %s, updated_at=now()",
            (network, symbol, new, entry, pnl, pnl))
    await alert(f"FILL {side} {size} {symbol} @ {price} (fee {fee:.4f})", kind="fill", network=network)


async def sync_fills(network: str) -> int:
    """Pull fills from the venue (paper: its own fill table) and apply them once each."""
    venue = venue_for(network)
    n = 0
    for f in await venue.new_fills():
        o = await db.fetchrow("SELECT id FROM orders WHERE network=%s AND client_order_id=%s", network, f["client_order_id"])
        await apply_fill(network, f["symbol"], f["side"], Decimal(str(f["price"])), Decimal(str(f["size"])),
                         Decimal(str(f["fee"])), str(o["id"]) if o else None, f["venue_trade_id"], f.get("ts"))
        n += 1
    return n


async def attach_children(network: str) -> int:
    """When an entry has filled, place its stop / take-profit ON THE VENUE (reduce-only triggers)."""
    rows = await db.fetch(
        "SELECT c.id FROM orders c JOIN orders p ON p.id=c.parent_id WHERE c.network=%s AND c.state='intent' "
        "AND p.state IN ('filled','partially_filled')", network)
    for r in rows:
        await submit(str(r["id"]), actor="oms")
    return len(rows)


async def cancel_children_if_flat(network: str, symbol: str) -> None:
    pos = await db.fetchrow("SELECT size FROM positions WHERE network=%s AND symbol=%s", network, symbol)
    if pos and pos["size"] != 0:
        return
    venue = venue_for(network)
    # Children of an entry that is still working (not filled yet) wait for it: "flat" only means the position
    # is closed if the entry already traded. (Bug found on the first testnet trade: the stop and take-profit of a
    # resting limit entry were cancelled on the next sync tick, so the entry would have filled unprotected.)
    for c in await db.fetch("SELECT c.* FROM orders c LEFT JOIN orders p ON p.id = c.parent_id "
                            "WHERE c.network=%s AND c.symbol=%s AND c.reduce_only AND c.state IN "
                            "('intent','acknowledged','submitted') AND (p.id IS NULL OR p.state NOT IN "
                            "('intent','submitted','acknowledged'))", network, symbol):
        if c["state"] != "intent":
            await venue.cancel(symbol, int(c["client_order_id"]), c["venue_order_id"])
        await transition(str(c["id"]), "cancelled", {"reason": "position flat"})


async def sync(network: str) -> dict:
    """One reconciliation tick: paper matching, order status refresh, fills, children, OCO cleanup."""
    venue = venue_for(network)
    if hasattr(venue, "tick"):
        await venue.tick()
    live = await db.fetch("SELECT * FROM orders WHERE network=%s AND state IN ('submitted','acknowledged','partially_filled')",
                          network)
    for o in live:
        ack = await venue.find_by_client_id(o["symbol"], int(o["client_order_id"]))
        if ack:
            await apply_ack(str(o["id"]), ack)
    fills = await sync_fills(network)
    children = await attach_children(network)
    for s in {o["symbol"] for o in live}:
        await cancel_children_if_flat(network, s)
    return {"orders_checked": len(live), "fills": fills, "children_sent": children}

