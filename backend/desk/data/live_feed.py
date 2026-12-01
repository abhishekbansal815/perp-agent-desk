"""Live market data over WebSocket, with a REST poller as a safety net.

- Subscribes to market_stats/{id} (mark, OI, funding) and order_book/{id} for every symbol.
- Sends a ping every 60 s (Lighter drops idle sockets after ~2 min).
- On disconnect: exponential backoff, reconnect, RESUBSCRIBE to every channel.
- Order book continuity: an update's begin_nonce must equal the previous nonce; on a gap we resubscribe.
- Every message updates `feed_health`, so the UI can show stale feeds.
- Snapshots are throttled into Postgres (one per symbol every SNAPSHOT_EVERY seconds).
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
from datetime import datetime, timezone
from decimal import Decimal

import websockets

from desk import db
from desk.config import network_profile, symbols
from desk.data.lighter_rest import LighterRest, _to_fraction

logger = logging.getLogger(__name__)
SNAPSHOT_EVERY = 30.0
# Latest live mark per symbol, updated on every WS message. The paper venue and the gate read this
# so latency reflects the real feed, not the 30 s database snapshot cadence.
LATEST: dict[str, dict] = {}
BOOK_EVERY = 60.0


async def mark_feed(feed: str, error: str | None = None, reconnect: bool = False) -> None:
    if error is None:
        await db.execute(
            "INSERT INTO feed_health (feed, last_msg_at) VALUES (%s, now()) "
            "ON CONFLICT (feed) DO UPDATE SET last_msg_at=now(), last_error=NULL, updated_at=now()", feed)
    else:
        await db.execute(
            "INSERT INTO feed_health (feed, last_error, reconnects) VALUES (%s, %s, %s) "
            "ON CONFLICT (feed) DO UPDATE SET last_error=EXCLUDED.last_error, "
            "reconnects=feed_health.reconnects + EXCLUDED.reconnects, updated_at=now()",
            feed, error, 1 if reconnect else 0)


class LiveFeed:
    def __init__(self, ws_url: str, rest: LighterRest):
        self.ws_url = ws_url
        self.rest = rest
        self.id_to_symbol: dict[int, str] = {}
        self.latest: dict[str, dict] = {}        # in-memory latest mark per symbol (used by the paper venue)
        self._last_saved: dict[str, float] = {}
        self._last_book: dict[str, float] = {}
        self._nonce: dict[int, int] = {}
        self._books: dict[int, dict] = {}
        self.stop = asyncio.Event()

    async def _subscribe_all(self, ws) -> None:
        for mid in self.id_to_symbol:
            await ws.send(json.dumps({"type": "subscribe", "channel": f"market_stats/{mid}"}))
            await ws.send(json.dumps({"type": "subscribe", "channel": f"order_book/{mid}"}))

    async def run(self) -> None:
        markets = await self.rest.markets()
        self.id_to_symbol = {markets[s].market_id: s for s in symbols() if s in markets}
        attempt = 0
        while not self.stop.is_set():
            try:
                async with websockets.connect(self.ws_url, ping_interval=None, max_size=2**23) as ws:
                    attempt = 0
                    self._nonce.clear()
                    await self._subscribe_all(ws)
                    pinger = asyncio.create_task(self._ping(ws))
                    try:
                        async for raw in ws:
                            await self._handle(ws, json.loads(raw))
                            if self.stop.is_set():
                                break
                    finally:
                        pinger.cancel()
            except Exception as e:  # noqa: BLE001 - any socket failure -> reconnect
                attempt += 1
                backoff = min(60.0, 2 ** attempt) + random.uniform(0, 1)
                logger.warning("ws disconnected (%s); reconnect in %.1fs", e, backoff)
                for s in self.id_to_symbol.values():
                    await mark_feed(f"ws:{s}", error=str(e)[:200], reconnect=True)
                await asyncio.sleep(backoff)

    async def _ping(self, ws) -> None:
        while True:
            await asyncio.sleep(60)
            await ws.send(json.dumps({"type": "ping"}))

    async def _handle(self, ws, msg: dict) -> None:
        mtype = msg.get("type", "")
        channel = msg.get("channel", "")
        if "market_stats" in mtype:
            stats = msg.get("market_stats", {})
            mid = int(stats.get("market_id", channel.split(":")[-1] if ":" in channel else -1))
            sym = self.id_to_symbol.get(mid)
            if not sym:
                return
            now = datetime.now(timezone.utc)
            snap = {
                "symbol": sym, "ts": now,
                "mark_price": Decimal(str(stats["mark_price"])),
                "index_price": Decimal(str(stats["index_price"])) if stats.get("index_price") else None,
                "open_interest": Decimal(str(stats["open_interest"])) if stats.get("open_interest") else None,
                "funding_rate": _to_fraction(stats["current_funding_rate"]) if stats.get("current_funding_rate") else None,
            }
            self.latest[sym] = snap
            LATEST[sym] = snap
            await mark_feed(f"ws:{sym}")
            loop_t = asyncio.get_running_loop().time()
            if loop_t - self._last_saved.get(sym, 0) >= SNAPSHOT_EVERY:
                self._last_saved[sym] = loop_t
                await save_snapshot(snap, "ws")
        elif "order_book" in mtype:
            ob = msg.get("order_book", {})
            mid = int(channel.split(":")[-1]) if ":" in channel else -1
            sym = self.id_to_symbol.get(mid)
            if not sym:
                return
            begin, nonce = ob.get("begin_nonce"), ob.get("nonce")
            if mtype.startswith("update") and mid in self._nonce and begin is not None and begin != self._nonce[mid]:
                logger.warning("order book gap on %s (expected %s got %s) - resubscribing", sym, self._nonce[mid], begin)
                await ws.send(json.dumps({"type": "unsubscribe", "channel": f"order_book/{mid}"}))
                await ws.send(json.dumps({"type": "subscribe", "channel": f"order_book/{mid}"}))
                self._nonce.pop(mid, None)
                self._books.pop(mid, None)
                return
            if nonce is not None:
                self._nonce[mid] = nonce
            book = self._books.setdefault(mid, {"bids": {}, "asks": {}})
            if mtype.startswith("subscribed"):
                book["bids"].clear()
                book["asks"].clear()
            for side in ("bids", "asks"):
                for lvl in ob.get(side, []):
                    if Decimal(str(lvl["size"])) == 0:
                        book[side].pop(lvl["price"], None)
                    else:
                        book[side][lvl["price"]] = lvl["size"]
            loop_t = asyncio.get_running_loop().time()
            if loop_t - self._last_book.get(sym, 0) >= BOOK_EVERY:
                self._last_book[sym] = loop_t
                bids = sorted(book["bids"].items(), key=lambda x: -float(x[0]))[:20]
                asks = sorted(book["asks"].items(), key=lambda x: float(x[0]))[:20]
                await db.execute("INSERT INTO orderbook_snapshots (symbol, ts, bids, asks) VALUES (%s, now(), %s, %s)",
                                 sym, db.J(bids), db.J(asks))


async def save_snapshot(snap: dict, source: str) -> None:
    await db.execute(
        "INSERT INTO market_snapshots (symbol, ts, mark_price, index_price, open_interest, funding_rate, source) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
        snap["symbol"], snap["ts"], snap["mark_price"], snap.get("index_price"), snap.get("open_interest"),
        snap.get("funding_rate"), source)


async def rest_poller(rest: LighterRest, stop: asyncio.Event, every: float = 300.0) -> None:
    """Every 5 minutes: REST snapshot + latest funding/candles, so data keeps flowing if the WS is down."""
    from desk.data.backfill import backfill_symbol
    while not stop.is_set():
        for s in symbols():
            try:
                snap = await rest.market_snapshot(s)
                await save_snapshot(snap, "rest")
                await db.execute(
                    "INSERT INTO orderbook_snapshots (symbol, ts, bids, asks) VALUES (%s,%s,%s,%s)",
                    s, snap["ts"], db.J((await rest.order_book(s))["bids"]), db.J([]))
                await backfill_symbol(rest, s, days=2)       # incremental top-up (idempotent)
                await mark_feed("rest:poller")
            except Exception as e:  # noqa: BLE001
                logger.warning("rest poll %s failed: %s", s, e)
                await mark_feed("rest:poller", error=str(e)[:200])
        try:
            await asyncio.wait_for(stop.wait(), timeout=every)
        except asyncio.TimeoutError:
            pass


async def main() -> None:
    from desk.common.logging import setup_logging
    setup_logging()
    await db.migrate()
    prof = network_profile()
    rest = LighterRest(prof.market_data_url)
    feed = LiveFeed(prof.ws_url, rest)
    from desk.data.news import news_loop
    await asyncio.gather(feed.run(), rest_poller(rest, feed.stop), news_loop(feed.stop))


if __name__ == "__main__":
    asyncio.run(main())
