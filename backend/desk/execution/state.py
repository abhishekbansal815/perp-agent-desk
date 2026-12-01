"""Order lifecycle as an explicit, persisted state machine.

    intent -> checked -> submitted -> acknowledged -> partially_filled -> filled
                 |           |              |                |
                 v           v              v                v
              rejected   rejected/expired  cancelled/expired cancelled

Any transition not in ALLOWED raises IllegalTransition. Every transition is written to
`order_events`, so an order's full history can be replayed.
"""
from __future__ import annotations

from desk import db

TERMINAL = {"filled", "cancelled", "rejected", "expired"}
ALLOWED: dict[str, set[str]] = {
    "intent": {"checked", "rejected", "cancelled"},
    "checked": {"submitted", "rejected", "cancelled"},
    "submitted": {"acknowledged", "partially_filled", "filled", "rejected", "cancelled", "expired"},
    "acknowledged": {"partially_filled", "filled", "cancelled", "expired"},
    "partially_filled": {"partially_filled", "filled", "cancelled", "expired"},
    "filled": set(),
    "cancelled": set(),
    "rejected": set(),
    "expired": set(),
}


class IllegalTransition(Exception):
    pass


def can_transition(frm: str, to: str) -> bool:
    return to in ALLOWED.get(frm, set())


async def transition(order_id: str, to: str, detail: dict | None = None, **fields) -> str:
    """Move an order to `to` atomically (row lock), recording the event. Returns the previous state."""
    async with db.tx() as c:
        cur = await c.execute("SELECT state FROM orders WHERE id=%s FOR UPDATE", (order_id,))
        row = await cur.fetchone()
        if row is None:
            raise KeyError(order_id)
        frm = row["state"]
        if frm == to and to != "partially_filled":
            return frm                                       # idempotent repeat
        if not can_transition(frm, to):
            raise IllegalTransition(f"{frm} -> {to}")
        sets = ["state=%s", "updated_at=now()"] + [f"{k}=%s" for k in fields]
        await c.execute(f"UPDATE orders SET {', '.join(sets)} WHERE id=%s", (to, *fields.values(), order_id))
        await c.execute("INSERT INTO order_events (order_id, from_state, to_state, detail) VALUES (%s,%s,%s,%s)",
                        (order_id, frm, to, db.J(detail or {})))
        return frm
