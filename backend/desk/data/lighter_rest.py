"""Lighter public REST client for market data.

- Rate limited: Lighter gives standard accounts ~60 requests/minute, so we space calls
  (settings.rest_min_interval_s) and never burst.
- Backoff: on 429 / 5xx / network errors we retry with exponential backoff + jitter.
- Read-only. Order placement lives in desk/execution/lighter_venue.py.
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import httpx

from desk.config import settings

logger = logging.getLogger(__name__)

# Lighter returns funding `rate` and `current_funding_rate` as PERCENT per hour (e.g. "0.0012" = 0.0012%).
# We store fractions. If live data shows otherwise, flip this one constant.
FUNDING_RATE_IS_PERCENT = True


class RateLimiter:
    """Simple spacing limiter: at most one request every `interval` seconds."""

    def __init__(self, interval: float):
        self.interval = interval
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def wait(self) -> None:
        async with self._lock:
            delay = self._last + self.interval - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._last = time.monotonic()


@dataclass
class MarketInfo:
    symbol: str
    market_id: int
    size_decimals: int
    price_decimals: int
    min_base_amount: Decimal
    min_quote_amount: Decimal
    taker_fee: Decimal
    maker_fee: Decimal


def _to_fraction(rate: str | float) -> Decimal:
    d = Decimal(str(rate))
    return d / 100 if FUNDING_RATE_IS_PERCENT else d


class LighterRest:
    def __init__(self, base_url: str, *, min_interval: float | None = None,
                 client: httpx.AsyncClient | None = None, max_retries: int = 5):
        self.base_url = base_url.rstrip("/")
        self.limiter = RateLimiter(settings().rest_min_interval_s if min_interval is None else min_interval)
        self.client = client or httpx.AsyncClient(timeout=15)
        self.max_retries = max_retries
        self._markets: dict[str, MarketInfo] | None = None

    async def close(self) -> None:
        await self.client.aclose()

    async def get(self, path: str, **params: Any) -> dict:
        url = f"{self.base_url}/api/v1/{path}"
        for attempt in range(self.max_retries + 1):
            await self.limiter.wait()
            try:
                r = await self.client.get(url, params=params)
                if r.status_code == 429 or r.status_code >= 500:
                    raise httpx.HTTPStatusError(f"retryable {r.status_code}", request=r.request, response=r)
                r.raise_for_status()
                return r.json()
            except (httpx.HTTPStatusError, httpx.TransportError) as e:
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status is not None and status < 500 and status != 429:
                    raise
                if attempt == self.max_retries:
                    raise
                backoff = min(30.0, (2 ** attempt)) + random.uniform(0, 0.5)
                logger.warning("lighter REST %s failed (%s), retry in %.1fs", path, e, backoff)
                await asyncio.sleep(backoff)
        raise RuntimeError("unreachable")

    # ---- markets -------------------------------------------------------------------------
    async def markets(self) -> dict[str, MarketInfo]:
        if self._markets is None:
            data = await self.get("orderBookDetails")
            out: dict[str, MarketInfo] = {}
            for m in data.get("order_book_details", []):
                if m.get("status", "active") != "active":
                    continue
                out[m["symbol"]] = MarketInfo(
                    symbol=m["symbol"], market_id=int(m["market_id"]),
                    size_decimals=int(m["size_decimals"]), price_decimals=int(m["price_decimals"]),
                    min_base_amount=Decimal(str(m["min_base_amount"])),
                    min_quote_amount=Decimal(str(m["min_quote_amount"])),
                    taker_fee=Decimal(str(m.get("taker_fee", "0"))) / 100,
                    maker_fee=Decimal(str(m.get("maker_fee", "0"))) / 100,
                )
            self._markets = out
        return self._markets

    async def market(self, symbol: str) -> MarketInfo:
        markets = await self.markets()
        if symbol not in markets:
            raise KeyError(f"unknown Lighter market {symbol}")
        return markets[symbol]

    async def market_snapshot(self, symbol: str) -> dict:
        """Mark price, open interest and current funding for one market (REST fallback for the WS feed)."""
        m = await self.market(symbol)
        data = await self.get("orderBookDetails", market_id=m.market_id)
        d = data["order_book_details"][0]
        return {
            "symbol": symbol,
            "ts": datetime.now(timezone.utc),
            "mark_price": Decimal(str(d.get("mark_price") or d["last_trade_price"])),
            "index_price": None,
            "open_interest": Decimal(str(d.get("open_interest", 0))),
            "funding_rate": None,
        }

    # ---- history -------------------------------------------------------------------------
    async def candles(self, symbol: str, resolution: str, start: datetime, end: datetime) -> list[dict]:
        m = await self.market(symbol)
        data = await self.get("candles", market_id=m.market_id, resolution=resolution,
                              start_timestamp=int(start.timestamp() * 1000),
                              end_timestamp=int(end.timestamp() * 1000), count_back=0)
        out = []
        for c in data.get("c") or data.get("candles") or []:
            t = int(c["t"])
            t = t // 1000 if t > 10**11 else t       # tolerate ms or s
            out.append({
                "ts": datetime.fromtimestamp(t, timezone.utc),
                "open": Decimal(str(c.get("o", 0))), "high": Decimal(str(c.get("h", 0))),
                "low": Decimal(str(c.get("l", 0))), "close": Decimal(str(c.get("c", 0))),
                "volume": Decimal(str(c.get("v", 0))),
            })
        return out

    async def fundings(self, symbol: str, start: datetime, end: datetime) -> list[dict]:
        m = await self.market(symbol)
        data = await self.get("fundings", market_id=m.market_id, resolution="1h",
                              start_timestamp=int(start.timestamp() * 1000),
                              end_timestamp=int(end.timestamp() * 1000), count_back=0)
        out = []
        for f in data.get("fundings", []):
            t = int(f["timestamp"])
            t = t // 1000 if t > 10**11 else t
            rate = _to_fraction(f["rate"])
            # direction "long" = longs paid shorts (positive funding); "short" = shorts paid longs.
            signed = rate if f.get("direction", "long") == "long" else -rate
            out.append({"ts": datetime.fromtimestamp(t, timezone.utc), "rate": signed})
        return out

    async def order_book(self, symbol: str, depth: int = 20) -> dict:
        m = await self.market(symbol)
        data = await self.get("orderBookOrders", market_id=m.market_id, limit=depth)
        bids = [[str(o["price"]), str(o.get("remaining_base_amount", o.get("size", "0")))] for o in data.get("bids", [])]
        asks = [[str(o["price"]), str(o.get("remaining_base_amount", o.get("size", "0")))] for o in data.get("asks", [])]
        return {"symbol": symbol, "ts": datetime.now(timezone.utc), "bids": bids, "asks": asks}
