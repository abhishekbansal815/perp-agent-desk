"""Thin async PostgreSQL layer (psycopg 3). Plain SQL on purpose: easy to read and explain."""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from desk.config import settings

_pool: AsyncConnectionPool | None = None
MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


async def pool() -> AsyncConnectionPool:
    global _pool
    if _pool is None:
        _pool = AsyncConnectionPool(settings().database_url, min_size=1, max_size=10, open=False,
                                    kwargs={"row_factory": dict_row, "autocommit": True, "options": "-c timezone=UTC"})
        await _pool.open()
    return _pool


async def close() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


@asynccontextmanager
async def conn() -> AsyncIterator[Any]:
    p = await pool()
    async with p.connection() as c:
        yield c


@asynccontextmanager
async def tx() -> AsyncIterator[Any]:
    """A connection inside a transaction (all-or-nothing)."""
    p = await pool()
    async with p.connection() as c:
        async with c.transaction():
            yield c


async def fetch(sql: str, *args: Any) -> list[dict]:
    async with conn() as c:
        cur = await c.execute(sql, args)
        return await cur.fetchall()


async def fetchrow(sql: str, *args: Any) -> dict | None:
    rows = await fetch(sql, *args)
    return rows[0] if rows else None


async def execute(sql: str, *args: Any) -> int:
    async with conn() as c:
        cur = await c.execute(sql, args)
        return cur.rowcount


async def migrate() -> None:
    async with conn() as c:
        for f in sorted(MIGRATIONS.glob("*.sql")):
            await c.execute(f.read_text())
        for net in ("paper", "testnet", "mainnet"):
            # mainnet starts locked and in approval mode; the others start unlocked, approval mode
            await c.execute(
                "INSERT INTO desk_state (network, mode, trading_unlocked) VALUES (%s, 'approval', %s) "
                "ON CONFLICT (network) DO NOTHING",
                (net, net != "mainnet"),
            )


def J(obj: Any) -> Jsonb:
    return Jsonb(obj)
