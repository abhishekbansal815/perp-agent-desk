"""Settings: everything that changes behaviour without a code change.

Two switches matter most:
  NETWORK_PROFILE  paper | testnet | mainnet   (operator only; agents and chat cannot change it)
  MODEL_PROFILE    free | free_local | paid | scripted

Secrets (venue keys, LLM keys) are only ever read from the environment here, on the server.
They never go to the browser, the logs, or a prompt.
"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = Path(os.environ.get("DESK_CONFIG_DIR", ROOT / "config"))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=(ROOT / ".env", ".env"), extra="ignore")

    database_url: str = "postgresql://desk:desk@localhost:5432/desk"
    network_profile: str = "paper"
    model_profile: str = "free"

    # Venue keys: one set per network, never loaded together (see venue_keys()).
    lighter_testnet_account_index: int | None = None
    lighter_testnet_api_key_index: int | None = None
    lighter_testnet_api_private_key: str | None = None
    lighter_mainnet_account_index: int | None = None
    lighter_mainnet_api_key_index: int | None = None
    lighter_mainnet_api_private_key: str | None = None

    # Web login (single user) and operator secret for privileged actions.
    desk_username: str = "trader"
    desk_password: str = "change-me"
    jwt_secret: str = "dev-only-jwt-secret-change-me-please-32b"
    operator_token: str = "operator-change-me"

    # Alerts
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None

    # Data
    rest_min_interval_s: float = 1.1   # stay well under Lighter's public REST limits
    news_feeds: str = "https://www.coindesk.com/arc/outboundfeeds/rss/,https://cointelegraph.com/rss"
    decision_horizon_hours: int = 24


@lru_cache
def settings() -> Settings:
    return Settings()


class Limits(BaseModel):
    symbol_allowlist: list[str]
    max_order_notional_usd: float
    max_position_notional_usd: float
    max_total_exposure_usd: float
    max_leverage: float
    max_daily_loss_usd: float
    price_band_bps: float
    stale_data_seconds: float
    require_stop_on_open: bool = True


class NetworkProfile(BaseModel):
    name: str
    venue: str
    venue_url: str | None = None
    market_data_url: str
    ws_url: str
    starts_locked: bool = False
    forced_mode: str | None = None
    starting_equity_usd: float = 10000
    limits: Limits


class ModelProfile(BaseModel):
    name: str
    tier: str
    base_url: str
    api_key_env: str | None
    default_model: str
    roles: dict[str, str] = {}
    prices: dict[str, dict[str, float]] = {}
    run_budget_usd: float = 0.0
    run_budget_tokens: int = 100000
    extra_body: dict[str, Any] = {}          # provider-specific request fields, e.g. {reasoning_effort: low}

    def model_for(self, role: str) -> str:
        return self.roles.get(role, self.default_model)

    def api_key(self) -> str | None:
        return os.environ.get(self.api_key_env) if self.api_key_env else None


def _load_yaml(name: str) -> dict[str, Any]:
    with open(CONFIG_DIR / name) as f:
        return yaml.safe_load(f)


@lru_cache
def networks_config() -> dict[str, Any]:
    return _load_yaml("networks.yaml")


def symbols() -> list[str]:
    return list(networks_config()["symbols"])


def network_profile(name: str | None = None) -> NetworkProfile:
    name = name or settings().network_profile
    raw = networks_config()["networks"][name]
    return NetworkProfile(name=name, **raw)


def model_profile(name: str | None = None) -> ModelProfile:
    name = name or settings().model_profile
    raw = _load_yaml("models.yaml")["profiles"][name]
    return ModelProfile(name=name, **raw)


def venue_keys(network: str) -> dict[str, Any] | None:
    """Return the key set for exactly one network. Testnet and mainnet keys are never loaded together."""
    s = settings()
    if network == "testnet":
        idx, kidx, key = s.lighter_testnet_account_index, s.lighter_testnet_api_key_index, s.lighter_testnet_api_private_key
    elif network == "mainnet":
        idx, kidx, key = s.lighter_mainnet_account_index, s.lighter_mainnet_api_key_index, s.lighter_mainnet_api_private_key
    else:
        return None
    if idx is None or kidx is None or not key:
        return None
    return {"account_index": int(idx), "api_key_index": int(kidx), "private_key": key}
