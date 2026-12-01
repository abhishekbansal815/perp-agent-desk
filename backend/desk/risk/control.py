"""Desk controls that only people may use: kill switch, re-arm, mode, network switch, mainnet unlock.

None of these use an LLM, so they work when the model provider is down. They are reachable from
the CLI, the web UI and (kill only, with a confirm card) the chat. Network switch and mainnet
unlock are OPERATOR actions: CLI or the admin endpoint with the operator token. No agent tool
and no chat tool can call them.
"""
from __future__ import annotations

import logging

from desk import db
from desk.alerts import alert
from desk.config import network_profile, settings
from desk.risk.gate import audit

logger = logging.getLogger(__name__)
NETWORKS = ("paper", "testnet", "mainnet")


async def active_network() -> str:
    r = await db.fetchrow("SELECT value FROM desk_settings WHERE key='active_network'")
    return r["value"] if r else settings().network_profile


async def state(network: str | None = None) -> dict:
    network = network or await active_network()
    r = await db.fetchrow("SELECT * FROM desk_state WHERE network=%s", network)
    prof = network_profile(network)
    return {"network": network, "mode": prof.forced_mode or r["mode"], "trading_unlocked": r["trading_unlocked"],
            "killed": r["killed"], "killed_at": r["killed_at"].isoformat() if r["killed_at"] else None,
            "killed_by": r["killed_by"], "is_mainnet": network == "mainnet", "limits": prof.limits.model_dump()}


async def kill(network: str, *, actor: str, flatten: bool = False) -> dict:
    """1) block new orders  2) cancel every open order on the venue  3) optionally flatten (reduce-only market)."""
    from desk.execution import oms
    from desk.execution.state import transition
    await db.execute("UPDATE desk_state SET killed=TRUE, killed_at=now(), killed_by=%s, updated_at=now() WHERE network=%s",
                     actor, network)
    venue = oms.venue_for(network)
    cancelled_venue, errors = 0, []
    try:
        cancelled_venue = await venue.cancel_all()
    except Exception as e:  # noqa: BLE001 - keep going: local state must still be safe
        errors.append(f"venue cancel_all: {e}")
    local = await db.fetch("SELECT id, state FROM orders WHERE network=%s AND state IN "
                           "('intent','checked','submitted','acknowledged','partially_filled')", network)
    for o in local:
        try:
            await transition(str(o["id"]), "cancelled", {"reason": "kill switch", "actor": actor})
        except Exception as e:  # noqa: BLE001
            errors.append(f"local {o['id']}: {e}")
    flattened = []
    if flatten:
        for p in await db.fetch("SELECT symbol FROM positions WHERE network=%s AND size <> 0", network):
            flattened.append(await oms.place_reduce(network, p["symbol"], 1.0, actor=f"kill:{actor}"))
    await audit(network, actor, "kill", None, {"flatten": flatten, "venue_cancelled": cancelled_venue,
                                              "local_cancelled": len(local), "flattened": flattened, "errors": errors})
    await alert(f"KILL SWITCH by {actor}: cancelled {len(local)} local orders, flatten={flatten}"
                + (f", errors={errors}" if errors else ""), kind="kill", network=network)
    return {"killed": True, "local_cancelled": len(local), "flattened": flattened, "errors": errors}


async def rearm(network: str, *, actor: str) -> dict:
    await db.execute("UPDATE desk_state SET killed=FALSE, updated_at=now() WHERE network=%s", network)
    await audit(network, actor, "rearm", None, {})
    await alert(f"desk re-armed by {actor}", kind="rearm", network=network)
    return {"killed": False}


async def set_mode(network: str, mode: str, *, actor: str) -> dict:
    if mode not in ("approval", "auto"):
        raise ValueError("mode must be approval or auto")
    if network_profile(network).forced_mode and mode != network_profile(network).forced_mode:
        raise PermissionError(f"{network} is pinned to {network_profile(network).forced_mode} mode")
    await db.execute("UPDATE desk_state SET mode=%s, updated_at=now() WHERE network=%s", mode, network)
    await audit(network, actor, "set_mode", None, {"mode": mode})
    return await state(network)


async def switch_network(network: str, *, actor: str) -> dict:
    """Operator only. Switching TO mainnet always (re)locks trading until an operator confirms."""
    if network not in NETWORKS:
        raise ValueError(f"unknown network {network}")
    if network == "mainnet":
        await db.execute("UPDATE desk_state SET trading_unlocked=FALSE, mode='approval' WHERE network='mainnet'")
    await db.execute("INSERT INTO desk_settings (key, value, updated_by) VALUES ('active_network', %s, %s) "
                     "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_by=EXCLUDED.updated_by, updated_at=now()",
                     network, actor)
    await audit(network, actor, "switch_network", None, {"to": network})
    await alert(f"active network switched to {network.upper()} by {actor}", kind="network", network=network)
    return await state(network)


async def unlock_mainnet(*, actor: str, confirm: str) -> dict:
    """Operator only, explicit confirmation phrase required. Mainnet then trades in APPROVAL mode with its own tighter limits."""
    if confirm != "I UNDERSTAND THIS IS REAL MONEY":
        raise PermissionError("confirmation phrase does not match")
    await db.execute("UPDATE desk_state SET trading_unlocked=TRUE, mode='approval' WHERE network='mainnet'")
    await audit("mainnet", actor, "unlock_mainnet", None, {})
    await alert(f"MAINNET UNLOCKED by {actor} (approval mode, mainnet limits)", kind="unlock", network="mainnet")
    return await state("mainnet")


async def lock_mainnet(*, actor: str) -> dict:
    await db.execute("UPDATE desk_state SET trading_unlocked=FALSE WHERE network='mainnet'")
    await audit("mainnet", actor, "lock_mainnet", None, {})
    return await state("mainnet")
