"""Lighter venue (testnet or mainnet). Same code for both; the profile decides URL and keys.

Keys: we sign with an API key registered on the account (a trade-only key), never the main
Ethereum wallet key. The key is read from the environment on the server and never logged.

Lighter specifics handled here:
  - prices / sizes are integers scaled by price_decimals / size_decimals (see rounding.py)
  - client_order_index is our idempotency key (an integer we generate and persist first)
  - nonces are managed by the SDK's nonce manager (optimistic, refreshed on error)
  - stops are real venue orders: ORDER_TYPE_STOP_LOSS, reduce_only=True, with a trigger price
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from decimal import Decimal

from desk.config import NetworkProfile
from desk.data.lighter_rest import LighterRest
from desk.execution.rounding import to_int
from desk.execution.venue import Ack, MarketRules, Venue, VenueOrder, VenuePosition, VenueTimeout

logger = logging.getLogger(__name__)
SEND_TIMEOUT_S = 10


class VenueNotConfigured(RuntimeError):
    pass


class LighterVenue(Venue):
    def __init__(self, profile: NetworkProfile, keys: dict | None):
        self.network = profile.name
        self.profile = profile
        self.keys = keys
        self.rest = LighterRest(profile.venue_url, min_interval=0.5)
        self._signer = None

    # ---- plumbing -----------------------------------------------------------------------
    def _client(self):
        if self.keys is None:
            raise VenueNotConfigured(f"no {self.network} API key configured (see README: setup_testnet_account)")
        if self._signer is None:
            import lighter  # imported lazily: paper mode never needs the native signer
            self._signer = lighter.SignerClient(url=self.profile.venue_url, account_index=self.keys["account_index"],
                                                api_private_keys={self.keys["api_key_index"]: self.keys["private_key"]})
            err = self._signer.check_client()
            if err:
                raise VenueNotConfigured(f"API key check failed: {err}")
        return self._signer

    def _auth(self) -> str:
        token, err = self._client().create_auth_token_with_expiry(api_key_index=self.keys["api_key_index"])
        if err:
            raise RuntimeError(f"auth token: {err}")
        return token

    async def close(self) -> None:
        await self.rest.close()
        if self._signer is not None:
            await self._signer.close()

    # ---- market info --------------------------------------------------------------------
    async def rules(self, symbol: str) -> MarketRules:
        m = await self.rest.market(symbol)
        return MarketRules(m.size_decimals, m.price_decimals, m.min_base_amount, m.min_quote_amount)

    async def mark(self, symbol: str) -> tuple[float, datetime]:
        snap = await self.rest.market_snapshot(symbol)            # from THIS network's endpoint
        return float(snap["mark_price"]), snap["ts"]

    # ---- orders -------------------------------------------------------------------------
    async def place(self, order: VenueOrder) -> Ack:
        client = self._client()
        m = await self.rest.market(order.symbol)
        base = to_int(order.size, m.size_decimals)
        is_ask = order.side == "sell"
        price = order.price
        if price is None:                                          # market/stop: worst acceptable price (5% band)
            mark, _ = await self.mark(order.symbol)
            price = Decimal(str(mark)) * (Decimal("0.95") if is_ask else Decimal("1.05"))
        price_i = to_int(price, m.price_decimals)
        tif = {"ioc": client.ORDER_TIME_IN_FORCE_IMMEDIATE_OR_CANCEL, "gtc": client.ORDER_TIME_IN_FORCE_GOOD_TILL_TIME,
               "post_only": client.ORDER_TIME_IN_FORCE_POST_ONLY}[order.time_in_force]
        otype = {"market": client.ORDER_TYPE_MARKET, "limit": client.ORDER_TYPE_LIMIT,
                 "stop_market": client.ORDER_TYPE_STOP_LOSS, "take_profit_market": client.ORDER_TYPE_TAKE_PROFIT}[order.order_type]
        trigger = to_int(order.trigger_price, m.price_decimals) if order.trigger_price is not None else client.NIL_TRIGGER_PRICE
        expiry = client.DEFAULT_IOC_EXPIRY if (order.order_type == "market" or tif == client.ORDER_TIME_IN_FORCE_IMMEDIATE_OR_CANCEL) \
            else client.DEFAULT_28_DAY_ORDER_EXPIRY
        if order.order_type in ("stop_market", "take_profit_market"):
            tif = client.ORDER_TIME_IN_FORCE_IMMEDIATE_OR_CANCEL       # trigger orders execute as IOC market once triggered
        try:
            _, resp, err = await asyncio.wait_for(
                client.create_order(m.market_id, order.client_order_id, base, price_i, is_ask, otype, tif,
                                    reduce_only=order.reduce_only, trigger_price=trigger, order_expiry=expiry),
                timeout=SEND_TIMEOUT_S)
        except asyncio.TimeoutError as e:
            raise VenueTimeout(f"no response in {SEND_TIMEOUT_S}s") from e
        if err:
            return Ack(venue_order_id="", status="rejected", reason=str(err)[:300])
        # sendTx only means "accepted for sequencing"; the order's real status is read back.
        for _ in range(10):
            await asyncio.sleep(0.5)
            found = await self.find_by_client_id(order.symbol, order.client_order_id)
            if found:
                return found
        return Ack(venue_order_id=str(getattr(resp, "tx_hash", "")), status="open")

    async def _orders(self, symbol: str, active: bool) -> list[dict]:
        m = await self.rest.market(symbol)
        path = "accountActiveOrders" if active else "accountInactiveOrders"
        params = {"account_index": self.keys["account_index"], "market_id": m.market_id, "auth": self._auth()}
        if not active:
            params["limit"] = 100
        data = await self.rest.get(path, **params)
        return data.get("orders", [])

    @staticmethod
    def _to_ack(o: dict) -> Ack:
        filled = Decimal(str(o.get("filled_base_amount", "0")))
        quote = Decimal(str(o.get("filled_quote_amount", "0")))
        st = str(o.get("status", "")).lower()
        if st.startswith("filled"):
            status = "filled"
        elif st.startswith("canceled") or st.startswith("cancelled") or st == "expired":
            status = "cancelled" if filled == 0 else "partially_filled"
        elif filled > 0:
            status = "partially_filled"
        else:
            status = "open"
        return Ack(venue_order_id=str(o.get("order_index", o.get("order_id", ""))), status=status, filled_size=filled,
                   avg_price=(quote / filled) if filled > 0 else None, reason=st if status == "cancelled" else None)

    async def find_by_client_id(self, symbol: str, client_order_id: int) -> Ack | None:
        for active in (True, False):
            for o in await self._orders(symbol, active):
                if int(o.get("client_order_index", -1)) == client_order_id:
                    return self._to_ack(o)
        return None

    async def cancel(self, symbol: str, client_order_id: int, venue_order_id: str | None) -> bool:
        m = await self.rest.market(symbol)
        if not venue_order_id:
            found = await self.find_by_client_id(symbol, client_order_id)
            venue_order_id = found.venue_order_id if found else None
        if not venue_order_id:
            return False
        _, _, err = await self._client().cancel_order(m.market_id, int(venue_order_id))
        return err is None

    async def cancel_all(self) -> int:
        client = self._client()
        _, _, err = await client.cancel_all_orders(client.CANCEL_ALL_TIF_IMMEDIATE, int(time.time() * 1000))
        if err:
            raise RuntimeError(f"cancel_all failed: {err}")
        return -1                                                   # venue does not report a count

    # ---- account ------------------------------------------------------------------------
    async def _account(self) -> dict:
        if self.keys is None:
            raise VenueNotConfigured(f"no {self.network} account configured")
        data = await self.rest.get("account", by="index", value=str(self.keys["account_index"]))
        return data["accounts"][0]

    async def positions(self) -> list[VenuePosition]:
        acc = await self._account()
        out = []
        for p in acc.get("positions", []):
            size = Decimal(str(p.get("position", "0")))
            if size == 0:
                continue
            sign = int(p.get("sign", 1))
            out.append(VenuePosition(
                symbol=p["symbol"], size=size * (1 if sign >= 0 else -1),
                entry_price=Decimal(str(p.get("avg_entry_price", "0"))),
                liquidation_price=Decimal(str(p.get("liquidation_price", "0"))),
                unrealized_pnl=Decimal(str(p.get("unrealized_pnl", "0"))),
                funding_paid=Decimal(str(p.get("total_funding_paid_out") or "0"))))
        return out

    async def open_orders(self) -> list[dict]:
        out = []
        from desk.config import symbols
        for s in symbols():
            for o in await self._orders(s, True):
                out.append({"client_order_id": int(o.get("client_order_index", 0)), "venue_order_id": str(o.get("order_index")),
                            "symbol": s, "side": "sell" if o.get("is_ask") else "buy", "order_type": o.get("type"),
                            "size": o.get("remaining_base_amount"), "price": o.get("price"),
                            "trigger_price": o.get("trigger_price"), "reduce_only": o.get("reduce_only")})
        return out

    async def account(self) -> dict:
        acc = await self._account()
        return {"network": self.network, "account_index": acc.get("index", self.keys["account_index"]),
                "address": acc.get("l1_address"), "equity_usd": float(acc.get("total_asset_value", 0) or 0),
                "available_usd": float(acc.get("available_balance", 0) or 0), "collateral_usd": float(acc.get("collateral", 0) or 0)}
