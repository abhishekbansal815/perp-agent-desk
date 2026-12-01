"""The desk service: glue between the pipeline and execution, plus the background loops.

run_analysis(): pipeline -> decision -> (if approved by the PM) OMS -> approval ticket or auto-send.
background(): live market data, order sync every few seconds, decision scoring hourly,
              and a reconciliation on startup.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from desk.agents.pipeline import run_pipeline
from desk.agents.scoring import score_due
from desk.config import network_profile
from desk.execution import oms
from desk.execution.reconcile import reconcile
from desk.execution.rounding import VenueRuleError
from desk.risk.control import active_network

logger = logging.getLogger(__name__)


async def run_analysis(symbol: str, *, actor: str = "ui", model_profile_name: str | None = None,
                       as_of: datetime | None = None, run_id: str | None = None) -> dict:
    network = await active_network()
    res = await run_pipeline(symbol, as_of, network=network, model_profile_name=model_profile_name, run_id=run_id)
    dec = res.get("decision")
    if dec and dec["action"] in ("approve", "resize") and as_of is None:
        try:
            res["execution"] = await oms.create_from_intent(dec["intent"], network=network, decision_id=dec["id"],
                                                            actor=f"pipeline:{actor}")
        except VenueRuleError as e:
            res["execution"] = {"state": "rejected", "reason": str(e)}
        except Exception as e:  # noqa: BLE001 - e.g. venue keys missing on testnet
            logger.exception("execution failed")
            res["execution"] = {"state": "error", "reason": str(e)[:300]}
    return res


async def sync_loop(stop: asyncio.Event, every: float = 5.0) -> None:
    while not stop.is_set():
        try:
            await oms.sync(await active_network())
        except Exception as e:  # noqa: BLE001
            logger.warning("sync failed: %s", e)
        try:
            await asyncio.wait_for(stop.wait(), timeout=every)
        except asyncio.TimeoutError:
            pass


async def scoring_loop(stop: asyncio.Event, every: float = 3600.0) -> None:
    while not stop.is_set():
        try:
            n = await score_due()
            if n:
                logger.info("scored %d decisions", n)
        except Exception as e:  # noqa: BLE001
            logger.warning("scoring failed: %s", e)
        try:
            await asyncio.wait_for(stop.wait(), timeout=every)
        except asyncio.TimeoutError:
            pass


async def background(stop: asyncio.Event) -> None:
    from desk.data.lighter_rest import LighterRest
    from desk.data.live_feed import LiveFeed, rest_poller
    from desk.data.news import news_loop
    net = await active_network()
    try:
        rep = await reconcile(net)
        logger.info("startup reconciliation on %s: ok=%s diffs=%d", net, rep["ok"], len(rep["diffs"]))
    except Exception as e:  # noqa: BLE001 - e.g. no keys for testnet yet
        logger.warning("startup reconciliation skipped: %s", e)
    prof = network_profile(net)
    rest = LighterRest(prof.market_data_url)
    feed = LiveFeed(prof.ws_url, rest)
    feed.stop = stop
    await asyncio.gather(feed.run(), rest_poller(rest, stop), news_loop(stop), sync_loop(stop), scoring_loop(stop),
                         return_exceptions=True)

