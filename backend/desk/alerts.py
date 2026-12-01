"""One alert channel: Telegram. Reports fills, gate rejections, the kill switch and pipeline failures.

If TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are not set, alerts are only logged (so paper mode needs no setup).
Every alert is prefixed with the active network so testnet and mainnet can never be confused.
"""
from __future__ import annotations

import logging

import httpx

from desk.config import settings

logger = logging.getLogger("desk.alerts")


async def alert(text: str, *, kind: str = "info", network: str | None = None) -> None:
    s = settings()
    net = (network or s.network_profile).upper()
    msg = f"[{net}] {kind.upper()}: {text}"
    logger.info(msg, extra={"extra": {"alert_kind": kind}})
    if not (s.telegram_bot_token and s.telegram_chat_id):
        return
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            await c.post(f"https://api.telegram.org/bot{s.telegram_bot_token}/sendMessage",
                         json={"chat_id": s.telegram_chat_id, "text": msg[:3900]})
    except Exception as e:  # noqa: BLE001 - alerts must never break trading
        logger.warning("telegram alert failed: %s", e)
