"""Venue rules: tick size (price step), lot size (size step) and minimum notional.

Lighter expresses these as decimals: price_decimals=2 means prices are multiples of 0.01,
size_decimals=4 means sizes are multiples of 0.0001. Orders are sent as INTEGERS scaled by
10**decimals. We always round in the SAFE direction:
  - size: down (never send more than intended)
  - buy limit price: down, sell limit price: up (never pay worse than intended)
  - protective stop trigger: rounded TOWARDS the position, so the stop never sits further away
    than the risk we approved (a long's stop is a sell trigger -> round UP; a short's -> round DOWN).
"""
from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal


class VenueRuleError(ValueError):
    pass


def step(decimals: int) -> Decimal:
    return Decimal(1).scaleb(-decimals)


def round_size(size: float | Decimal, size_decimals: int) -> Decimal:
    return Decimal(str(size)).quantize(step(size_decimals), rounding=ROUND_FLOOR)


def round_price(price: float | Decimal, price_decimals: int, side: str, *, kind: str = "limit") -> Decimal:
    p = Decimal(str(price))
    if kind == "limit":
        mode = ROUND_FLOOR if side == "buy" else ROUND_CEILING
    else:  # protective trigger for a position: `side` is the ORDER side (sell protects a long)
        mode = ROUND_CEILING if side == "sell" else ROUND_FLOOR
    return p.quantize(step(price_decimals), rounding=mode)


def to_int(value: Decimal, decimals: int) -> int:
    return int((value * (Decimal(10) ** decimals)).to_integral_value())


def check_min_notional(size: Decimal, price: Decimal, min_base: Decimal, min_quote: Decimal) -> None:
    if size <= 0:
        raise VenueRuleError("size rounds to zero at this lot size")
    if size < min_base:
        raise VenueRuleError(f"size {size} below minimum {min_base}")
    if size * price < min_quote:
        raise VenueRuleError(f"notional {size * price} below minimum {min_quote}")
