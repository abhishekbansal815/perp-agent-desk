"""One-time, free setup of a Lighter TESTNET account. No real money anywhere. Safe to re-run: it resumes.

What it does:
  1. creates a throwaway Ethereum key (it only ever holds fake testnet funds) and SAVES IT FIRST
     to ../.env.testnet.local, so nothing is lost if a later step has to wait
  2. asks Lighter's testnet faucet for free test USDC
  3. waits for the account to appear (see note below) and finds its index
  4. generates a trade-only API key and registers it on the account (signed with the throwaway key)
  5. writes the LIGHTER_TESTNET_* lines into ../.env.testnet.local (never printed, never committed)

Note (found on the first real run, Dec 2026): the faucet endpoint answers "ok" at once, but the account is
NOT created at once. Lighter's relayer later sends a Sepolia (L1) transaction from its Faucet contract that
deposits the test USDC, and the account only exists after that deposit is processed. That can take minutes
or many hours. So this script saves the wallet first and can simply be run again later to finish.

Run (inside WSL, from the repo root):   make setup-testnet            (or ARGS=--wait-minutes=30)
Start over with a NEW wallet:          make setup-testnet ARGS=--force
Then copy the LIGHTER_TESTNET_* lines from .env.testnet.local into .env
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import httpx

try:                                    # the SDK knows the current testnet host (it moved in 2026)
    from lighter.endpoint_profiles import TESTNET as _P
    TESTNET = _P.api_url
except Exception:                       # older SDKs
    TESTNET = "https://api.testnet.lighter.xyz"
TESTNET = os.environ.get("LIGHTER_TESTNET_URL", TESTNET)
API_KEY_INDEX = 4                      # 0-3 are reserved for Lighter's own apps
OUT = Path(__file__).resolve().parents[2] / ".env.testnet.local"


def get(path: str, **params):
    for attempt in range(5):
        try:
            r = httpx.get(f"{TESTNET}/api/v1/{path}", params=params, timeout=20)
            if r.status_code < 500:
                return r.json()
            print(f"  ({path} answered HTTP {r.status_code})")
        except httpx.HTTPError as e:
            print(f"  ({path} attempt {attempt + 1} failed: {e})")
        time.sleep(2 + attempt * 2)
    raise SystemExit(f"Lighter testnet ({TESTNET}) did not answer {path}. Try again in a few minutes.")


def read_state() -> dict:
    if not OUT.exists():
        return {}
    out = {}
    for line in OUT.read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def write_state(st: dict) -> None:
    lines = ["# Lighter TESTNET (fake money). Copy the 3 LIGHTER_TESTNET_* lines into .env once they appear.",
             f"TESTNET_PUBLIC_ADDRESS={st['TESTNET_PUBLIC_ADDRESS']}",
             f"TESTNET_FAUCET_REQUESTED_AT={st.get('TESTNET_FAUCET_REQUESTED_AT', '')}"]
    for k in ("LIGHTER_TESTNET_ACCOUNT_INDEX", "LIGHTER_TESTNET_API_KEY_INDEX", "LIGHTER_TESTNET_API_PRIVATE_KEY"):
        if st.get(k):
            lines.append(f"{k}={st[k]}")
    lines += ["# Throwaway wallet key that owns the testnet account. Keep it private; never paste it anywhere.",
              f"TESTNET_WALLET_PRIVATE_KEY_DO_NOT_SHARE={st['TESTNET_WALLET_PRIVATE_KEY_DO_NOT_SHARE']}", ""]
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text("\n".join(lines))
    os.chmod(tmp, 0o600)
    tmp.replace(OUT)


def find_account(address: str) -> int | None:
    data = get("accountsByL1Address", l1_address=address)
    subs = data.get("sub_accounts") or []
    master = [s for s in subs if int(s.get("account_type", 0)) == 0] or subs
    return int(master[0]["index"]) if master else None


async def main() -> None:
    from eth_account import Account
    import lighter

    wait_minutes = 3.0
    for a in sys.argv[1:]:
        if a.startswith("--wait-minutes="):
            wait_minutes = float(a.split("=", 1)[1])
    print(f"Testnet API: {TESTNET}")

    st = {} if "--force" in sys.argv else read_state()
    if st.get("LIGHTER_TESTNET_API_PRIVATE_KEY"):
        print(f"Already finished. Account {st['LIGHTER_TESTNET_ACCOUNT_INDEX']}, address {st['TESTNET_PUBLIC_ADDRESS']}.")
        print("Copy the LIGHTER_TESTNET_* lines into .env. (Use ARGS=--force only to start over with a new wallet.)")
        return

    if not st.get("TESTNET_WALLET_PRIVATE_KEY_DO_NOT_SHARE"):
        acct = Account.create()
        st = {"TESTNET_PUBLIC_ADDRESS": acct.address, "TESTNET_WALLET_PRIVATE_KEY_DO_NOT_SHARE": acct.key.hex()}
        write_state(st)                                  # saved BEFORE anything can fail or wait
        print(f"1) New throwaway testnet wallet saved: {acct.address}  (public address, safe to share)")
    else:
        acct = Account.from_key(st["TESTNET_WALLET_PRIVATE_KEY_DO_NOT_SHARE"])
        print(f"1) Resuming with saved wallet {acct.address}")

    account_index = find_account(acct.address)
    if account_index is None and not st.get("TESTNET_FAUCET_REQUESTED_AT"):
        print("2) Requesting free test USDC from the faucet ...")
        faucet = get("faucet", l1_address=acct.address)
        print(f"   faucet answered: code={faucet.get('code')} {faucet.get('message', '')}")
        st["TESTNET_FAUCET_REQUESTED_AT"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        write_state(st)
    elif account_index is None:
        print(f"2) Faucet already requested at {st['TESTNET_FAUCET_REQUESTED_AT']} (not asking again).")

    if account_index is None:
        print(f"3) Waiting up to {wait_minutes:g} min for Lighter to create the account (the faucet deposit is processed "
              "on Sepolia by Lighter's relayer, which can be slow) ...")
        deadline = time.time() + wait_minutes * 60
        while account_index is None and time.time() < deadline:
            time.sleep(15)
            account_index = find_account(acct.address)
        if account_index is None:
            print("   Not there yet. Nothing is lost: the wallet is saved. Run `make setup-testnet` again later")
            print("   (e.g. every hour, or ARGS=--wait-minutes=60) and it will continue from here.")
            raise SystemExit(2)
    print(f"3) Account index: {account_index}")
    st["LIGHTER_TESTNET_ACCOUNT_INDEX"] = str(account_index)

    print("4) Creating and registering a trade-only API key ...")
    priv, pub, err = lighter.create_api_key()
    if err:
        raise SystemExit(f"could not generate API key: {err}")
    client = lighter.SignerClient(url=TESTNET, account_index=account_index, api_private_keys={API_KEY_INDEX: priv})
    try:
        _, err = await client.change_api_key(eth_private_key=acct.key.hex(), new_pubkey=pub, api_key_index=API_KEY_INDEX)
        if err:
            raise SystemExit(f"could not register API key: {err}")
        for _ in range(60):
            time.sleep(1)
            if client.check_client() is None:
                break
        else:
            raise SystemExit("API key not active yet; run `make setup-testnet` again in a minute.")
    finally:
        await client.close()

    st.update({"LIGHTER_TESTNET_API_KEY_INDEX": str(API_KEY_INDEX), "LIGHTER_TESTNET_API_PRIVATE_KEY": priv})
    write_state(st)
    print(f"5) Done. Credentials saved to {OUT.name} (not printed here, not committed to git).")
    print(f"   Public testnet address (testnet evidence): {acct.address}")


if __name__ == "__main__":
    asyncio.run(main())
