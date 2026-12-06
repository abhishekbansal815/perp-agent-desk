"""Command line for operators. Works without the web app and without an LLM (kill, rearm, status, network).

  desk status                         active network, mode, kill state, feeds
  desk kill [--flatten]               cancel all open orders, optionally close positions, block new orders
  desk rearm                          allow trading again after a kill
  desk mode approval|auto             (mainnet is pinned to approval)
  desk network paper|testnet|mainnet  OPERATOR: switch the whole desk (mainnet arrives LOCKED)
  desk unlock-mainnet                 OPERATOR: asks you to type the confirmation phrase
  desk lock-mainnet
  desk backfill [--days 30]           idempotent, resumable
  desk run BTC [--profile free]       one full agent run (+ execution per mode)
  desk reconcile                      compare local book with the venue and report differences
  desk account                        read the active venue account (proves keys + connectivity)
  desk score                          score decisions older than the horizon
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys

from desk import db
from desk.common.logging import setup_logging


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


async def _main(args: argparse.Namespace) -> int:
    from desk.risk import control
    await db.migrate()
    net = args.network or await control.active_network()
    try:
        if args.cmd == "status":
            from desk.data.tools import feed_status
            _print({"desk": await control.state(net), "feeds": await feed_status()})
        elif args.cmd == "kill":
            _print(await control.kill(net, actor="cli", flatten=args.flatten))
        elif args.cmd == "rearm":
            _print(await control.rearm(net, actor="cli"))
        elif args.cmd == "mode":
            _print(await control.set_mode(net, args.value, actor="cli"))
        elif args.cmd == "network":
            _print(await control.switch_network(args.value, actor="cli:operator"))
        elif args.cmd == "unlock-mainnet":
            phrase = input('Type exactly "I UNDERSTAND THIS IS REAL MONEY" to unlock mainnet: ')
            _print(await control.unlock_mainnet(actor="cli:operator", confirm=phrase.strip()))
        elif args.cmd == "lock-mainnet":
            _print(await control.lock_mainnet(actor="cli:operator"))
        elif args.cmd == "backfill":
            from desk.data.backfill import main as bf
            await bf(args.days)
        elif args.cmd == "run":
            from desk.service import run_analysis
            res = await run_analysis(args.value.upper(), actor="cli", model_profile_name=args.profile)
            _print(res)
        elif args.cmd == "reconcile":
            from desk.execution.reconcile import reconcile
            _print(await reconcile(net))
        elif args.cmd == "account":
            from desk.execution import oms
            v = oms.venue_for(net)
            _print({"account": await v.account(), "positions": [p.__dict__ for p in await v.positions()],
                    "open_orders": await v.open_orders(), "trading": await control.state(net)})
        elif args.cmd == "alert-test":
            from desk.alerts import alert
            from desk.config import settings
            s = settings()
            await alert(f"Test alert from the Perp Desk ({net}). If you can read this, Telegram alerts work.",
                        kind="test", network=net)
            _print({"telegram_configured": bool(s.telegram_bot_token and s.telegram_chat_id)})
        elif args.cmd == "score":
            from desk.agents.scoring import score_due
            _print({"scored": await score_due()})
        return 0
    finally:
        from desk.execution import oms        # close venue HTTP sessions, or Python logs "Unclosed client session" at exit
        for v in list(oms._venues.values()):
            try:
                await v.close()
            except Exception:
                pass
        await db.close()


def main() -> None:
    setup_logging("WARNING")
    ap = argparse.ArgumentParser(prog="desk", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["status", "kill", "rearm", "mode", "network", "unlock-mainnet", "lock-mainnet",
                                    "backfill", "run", "reconcile", "account", "score", "alert-test"])
    ap.add_argument("value", nargs="?")
    ap.add_argument("--flatten", action="store_true")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--profile", default=None, help="model profile: free | free_local | paid | scripted")
    ap.add_argument("--network", default=None, help="override target network for this command")
    sys.exit(asyncio.run(_main(ap.parse_args())))


if __name__ == "__main__":
    main()
