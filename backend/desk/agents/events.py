"""Run events: every stage writes here; the web app streams them live (SSE) and replays them later."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any

from desk import db

# In-process fan-out so the API can push events without polling the database.
_subscribers: dict[str, set[asyncio.Queue]] = defaultdict(set)


async def emit(run_id: str, stage: str, kind: str, payload: Any, agent: str | None = None) -> None:
    row = await db.fetchrow(
        "INSERT INTO run_events (run_id, stage, agent, kind, payload) VALUES (%s,%s,%s,%s,%s) RETURNING id, ts",
        run_id, stage, agent, kind, db.J(payload))
    event = {"id": row["id"], "run_id": run_id, "stage": stage, "agent": agent, "kind": kind,
             "payload": payload, "ts": row["ts"].isoformat()}
    for q in list(_subscribers.get(run_id, ())) + list(_subscribers.get("*", ())):
        q.put_nowait(event)


def subscribe(run_id: str = "*") -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue(maxsize=1000)
    _subscribers[run_id].add(q)
    return q


def unsubscribe(run_id: str, q: asyncio.Queue) -> None:
    _subscribers[run_id].discard(q)
