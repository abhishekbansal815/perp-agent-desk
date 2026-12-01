"""One-time, free setup of a Lighter TESTNET account. No real money anywhere.

What it does:
  1. creates a brand-new throwaway Ethereum key (it only ever holds fake testnet funds)
  2. asks Lighter's testnet faucet for free test USDC (this also creates the Lighter account)
  3. finds the account index
  4. generates a trade-only API key and registers it on the account (signed with the throwaway key)
  5. writes everything into ../.env.testnet.local (never printed, never committed)

Run (inside WSL, from the repo root):   python backend/scripts/setup_testnet_account.py
Then copy the LIGHTER_TESTNET_* lines from .env.testnet.local into .env
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import httpx

TESTNET = "https://testnet.zklighter.elliot.ai"
API_KEY_INDEX = 4                      # 0-3 are reserved for Lighter's own apps
OUT = Path(__file__).resolve().parents[2] / ".env.testnet.local"


def get(path: str, **params):
    for attempt in range(5):
        try:
            r = httpx.get(f"{TESTNET}/api/v1/{path}", params=params, timeout=20)
            if r.status_code < 500:
                return r.json()
        except httpx.HTTPError as e:
            print(f"  ({path} attempt {attempt + 1} failed: {e})")
        time.sleep(2 + attempt * 2)
    raise SystemExit(f"Lighter testnet did not answer {path}. Try again in a few minutes.")


async def main() -> None:
    from eth_account import Account
    import lighter

    if OUT.exists() and "--force" not in sys.argv:
        raise SystemExit(f"{OUT} already exists. Re-run with --force to create a NEW account.")

    acct = Account.create()
    print(f"1) New throwaway testnet wallet: {acct.address}  (public address, safe to share)")

    print("2) Requesting free test USDC from the faucet ...")
    faucet = get("faucet", l1_address=acct.address)
    print(f"   faucet answered: code={faucet.get('code')} {faucet.get('message', '')}")

    print("3) Waiting for the account to appear ...")
    account_index = None
    for _ in range(30):
        data = get("accountsByL1Address", l1_address=acct.address)
        subs = data.get("sub_accounts") or []
        master = [s for s in subs if int(s.get("account_type", 0)) == 0] or subs
        if master:
            account_index = int(master[0]["index"])
            break
        time.sleep(2)
    if account_index is None:
        raise SystemExit("Account was not created. The faucet is sometimes flaky: run again with --force.")
    print(f"   account index: {account_index}")

    print("4) Creating and registering a trade-only API key ...")
    priv, pub, err = lighter.create_api_key()
    if err:
        raise SystemExit(f"could not generate API key: {err}")
    client = lighter.SignerClient(url=TESTNET, account_index=account_index, api_private_keys={API_KEY_INDEX: priv})
    _, err = await client.change_api_key(eth_private_key=acct.key.hex(), new_pubkey=pub, api_key_index=API_KEY_INDEX)
    if err:
        raise SystemExit(f"could not register API key: {err}")
    for _ in range(30):
        time.sleep(1)
        if client.check_client() is None:
            break
    else:
        raise SystemExit("API key not active yet; wait a minute and check `desk account --network testnet`.")
    await client.close()

    OUT.write_text(
        "# Lighter TESTNET credentials (fake money). Copy the 3 LIGHTER_TESTNET_* lines into .env\n"
        f"# public address (share this with Grull as testnet evidence): {acct.address}\n"
        f"LIGHTER_TESTNET_ACCOUNT_INDEX={account_index}\n"
        f"LIGHTER_TESTNET_API_KEY_INDEX={API_KEY_INDEX}\n"
        f"LIGHTER_TESTNET_API_PRIVATE_KEY={priv}\n"
        "# Throwaway wallet key that owns the account. Only needed to re-register an API key. Keep it private.\n"
        f"TESTNET_WALLET_PRIVATE_KEY_DO_NOT_SHARE={acct.key.hex()}\n")
    os.chmod(OUT, 0o600)
    print(f"5) Done. Credentials saved to {OUT} (not printed here, not committed to git).")
    print(f"   Public testnet address: {acct.address}")


if __name__ == "__main__":
    asyncio.run(main())
