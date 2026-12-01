"""News source: public crypto RSS feeds (free, no key), stored with their PUBLICATION time.

News text is UNTRUSTED data. It is only ever shown to models inside a clearly marked block,
and nothing in it can trigger a tool call or change a limit (see desk/chat and the evals).
"""
from __future__ import annotations

import asyncio
import calendar
import logging
import re
from datetime import datetime, timezone

import feedparser
import httpx

from desk import db
from desk.config import settings, symbols

logger = logging.getLogger(__name__)

ALIASES = {"BTC": ["bitcoin", "btc"], "ETH": ["ethereum", "ether", "eth"], "SOL": ["solana", "sol"]}


def tag_symbols(text: str) -> list[str]:
    t = text.lower()
    return [s for s in symbols() if any(re.search(rf"\b{a}\b", t) for a in ALIASES.get(s, [s.lower()]))]


def parse_feed(xml: str, source: str) -> list[dict]:
    feed = feedparser.parse(xml)
    out = []
    for e in feed.entries:
        st = e.get("published_parsed") or e.get("updated_parsed")
        if not st or not e.get("link"):
            continue                              # no publication time -> not point-in-time safe, skip
        published = datetime.fromtimestamp(calendar.timegm(st), timezone.utc)
        title = re.sub(r"\s+", " ", e.get("title", "")).strip()
        summary = re.sub(r"<[^>]+>", " ", e.get("summary", ""))[:1000]
        out.append({"source": source, "url": e["link"], "title": title, "summary": summary,
                    "published_at": published, "symbols": tag_symbols(f"{title} {summary}")})
    return out


async def ingest_once(client: httpx.AsyncClient | None = None) -> int:
    own = client is None
    client = client or httpx.AsyncClient(timeout=15, follow_redirects=True,
                                         headers={"User-Agent": "perp-desk/0.1 (+research)"})
    n = 0
    try:
        for url in [u.strip() for u in settings().news_feeds.split(",") if u.strip()]:
            try:
                r = await client.get(url)
                r.raise_for_status()
                items = parse_feed(r.text, source=httpx.URL(url).host)
                for it in items:
                    n += await db.execute(
                        "INSERT INTO news_items (source, url, title, summary, published_at, symbols) "
                        "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (url) DO NOTHING",
                        it["source"], it["url"], it["title"], it["summary"], it["published_at"], it["symbols"])
                await db.execute("INSERT INTO feed_health (feed, last_msg_at) VALUES ('news', now()) "
                                 "ON CONFLICT (feed) DO UPDATE SET last_msg_at=now(), last_error=NULL, updated_at=now()")
            except Exception as e:  # noqa: BLE001
                logger.warning("news feed %s failed: %s", url, e)
                await db.execute("INSERT INTO feed_health (feed, last_error) VALUES ('news', %s) "
                                 "ON CONFLICT (feed) DO UPDATE SET last_error=EXCLUDED.last_error, updated_at=now()", str(e)[:200])
    finally:
        if own:
            await client.aclose()
    return n


async def news_loop(stop: asyncio.Event, every: float = 600.0) -> None:
    while not stop.is_set():
        await ingest_once()
        try:
            await asyncio.wait_for(stop.wait(), timeout=every)
        except asyncio.TimeoutError:
            pass
