"""Restart reconciliation: compare our local book with the venue's, REPORT the differences.

What we do automatically (because it only resolves our OWN uncertainty, and is logged as an
order event):
  - an order we marked `submitted` (we crashed mid-send) that the venue knows -> take the venue's status
  - an order we marked `submitted` that the venue does NOT know -> expired (it never arrived)

What we do NOT do: silently overwrite positions or open orders that disagree. Those differences
are written to `reconciliations`, sent as an alert and shown in the UI for a person to resolve.
"""
from __future__ import annotations

import logging
from decimal import Decimal

from desk import db
from desk.alerts import alert
from desk.execution import oms
from desk.execution.state import transition

logger = logging.getLogger(__name__)


async def reconcile(network: str) -> dict:
    venue = oms.venue_for(network)
    diffs: list[dict] = []

    # 1) orders left in flight by a crash
    for o in await db.fetch("SELECT * FROM orders WHERE network=%s AND state IN ('checked','submitted')", network):
        ack = await venue.find_by_client_id(o["symbol"], int(o["client_order_id"]))
        if ack is None:
            if o["state"] == "submitted":
                await transition(str(o["id"]), "expired", {"reconcile": "venue has no order with this client id"})
                diffs.append({"type": "in_flight_not_on_venue", "order_id": str(o["id"]), "action": "marked expired"})
            else:
                # gate passed but never sent: safe to send now with the SAME client id
                diffs.append({"type": "checked_not_sent", "order_id": str(o["id"]), "action": "left for operator"})
        else:
            if o["state"] == "checked":
                await transition(str(o["id"]), "submitted", {"reconcile": "found on venue"})
            await oms.apply_ack(str(o["id"]), ack)
            diffs.append({"type": "in_flight_found_on_venue", "order_id": str(o["id"]), "venue_status": ack.status})

    await oms.sync_fills(network)

    # 2) open orders: venue vs local
    venue_open = {int(o["client_order_id"]): o for o in await venue.open_orders()}
    local_open = {int(r["client_order_id"]): r for r in await db.fetch(
        "SELECT * FROM orders WHERE network=%s AND state IN ('acknowledged','partially_filled')", network)}
    for cid in venue_open.keys() - local_open.keys():
        diffs.append({"type": "open_on_venue_not_local", "client_order_id": cid, "order": _clean(venue_open[cid])})
    for cid in local_open.keys() - venue_open.keys():
        diffs.append({"type": "open_local_not_on_venue", "client_order_id": cid, "order_id": str(local_open[cid]["id"])})

    # 3) positions: venue vs local
    venue_pos = {p.symbol: p.size for p in await venue.positions()}
    local_pos = {r["symbol"]: r["size"] for r in await db.fetch("SELECT symbol, size FROM positions WHERE network=%s", network)}
    for sym in set(venue_pos) | set(local_pos):
        v, l_ = Decimal(str(venue_pos.get(sym, 0))), Decimal(str(local_pos.get(sym, 0)))
        if v != l_:
            diffs.append({"type": "position_mismatch", "symbol": sym, "venue": str(v), "local": str(l_)})

    reportable = [d for d in diffs if d["type"] not in ("in_flight_found_on_venue",)]
    ok = not any(d["type"] in ("open_on_venue_not_local", "open_local_not_on_venue", "position_mismatch") for d in diffs)
    await db.execute("INSERT INTO reconciliations (network, ok, diffs) VALUES (%s,%s,%s)", network, ok, db.J(diffs))
    if reportable:
        await alert(f"reconciliation: {len(reportable)} difference(s): " + "; ".join(d["type"] for d in reportable),
                    kind="reconcile", network=network)
    return {"network": network, "ok": ok, "diffs": diffs}


def _clean(o: dict) -> dict:
    return {k: (str(v) if isinstance(v, Decimal) else v) for k, v in o.items()}
