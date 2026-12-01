"""One interface, three targets: paper, Lighter testnet, Lighter mainnet.

The OMS only talks to `Venue`. Switching network changes which implementation (and which
endpoints/keys) is built here; the code path is identical.
"""
from __future__ import annotations

import abc
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal


@dataclass
class VenueOrder:
    client_order_id: int
    symbol: str
    side: str                 # buy | sell
    order_type: str           # market | limit | stop_market | take_profit_market
    size: Decimal
    price: Decimal | None     # limit price, or worst acceptable price for market/stop
    trigger_price: Decimal | None
    reduce_only: bool
    time_in_force: str        # gtc | ioc | post_only


@dataclass
class Ack:
    venue_order_id: str
    status: str               # open | filled | partially_filled | rejected
    filled_size: Decimal = Decimal(0)
    avg_price: Decimal | None = None
    reason: str | None = None
    fills: list[dict] = field(default_factory=list)


@dataclass
class VenuePosition:
    symbol: str
    size: Decimal             # signed
    entry_price: Decimal | None
    liquidation_price: Decimal | None = None
    unrealized_pnl: Decimal | None = None
    funding_paid: Decimal | None = None


@dataclass
class MarketRules:
    size_decimals: int
    price_decimals: int
    min_base: Decimal
    min_quote: Decimal


class VenueTimeout(Exception):
    """The request may or may not have reached the venue. Caller must look the order up before retrying."""


class Venue(abc.ABC):
    network: str

    @abc.abstractmethod
    async def rules(self, symbol: str) -> MarketRules: ...

    @abc.abstractmethod
    async def mark(self, symbol: str) -> tuple[float, datetime]:
        """Mark price ON THIS NETWORK and the timestamp of the data it came from."""

    @abc.abstractmethod
    async def place(self, order: VenueOrder) -> Ack: ...

    @abc.abstractmethod
    async def find_by_client_id(self, symbol: str, client_order_id: int) -> Ack | None: ...

    @abc.abstractmethod
    async def cancel(self, symbol: str, client_order_id: int, venue_order_id: str | None) -> bool: ...

    @abc.abstractmethod
    async def cancel_all(self) -> int: ...

    @abc.abstractmethod
    async def positions(self) -> list[VenuePosition]: ...

    @abc.abstractmethod
    async def open_orders(self) -> list[dict]: ...

    @abc.abstractmethod
    async def account(self) -> dict: ...

    async def new_fills(self) -> list[dict]:
        """Fills not yet reported (paper venue). Live venues report fills via polling in sync()."""
        return []

    async def close(self) -> None:
        return None


def build_venue(network: str) -> Venue:
    from desk.config import network_profile, venue_keys
    prof = network_profile(network)
    if prof.venue == "paper":
        from desk.execution.paper_venue import PaperVenue
        return PaperVenue(prof)
    from desk.execution.lighter_venue import LighterVenue
    keys = venue_keys(network)                # ONLY this network's keys are loaded
    return LighterVenue(prof, keys)
