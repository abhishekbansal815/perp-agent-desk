"""One provider interface for every model.

Groq, Ollama, OpenRouter and OpenAI all expose the OpenAI-compatible `/chat/completions`
endpoint, so a single HTTP client covers free and paid tiers. Which one is used is decided
by config/models.yaml + MODEL_PROFILE. Each agent role can get its own model.

Every call is metered (tokens, cost, latency) into `llm_calls`, and checked against the
per-run budget BEFORE it is made, so a run stops cleanly instead of overspending.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

from desk import db
from desk.config import ModelProfile, model_profile

logger = logging.getLogger(__name__)


class BudgetExceeded(Exception):
    pass


class LLMUnavailable(Exception):
    pass


@dataclass
class Usage:
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0


@dataclass
class RunBudget:
    max_tokens: int
    max_usd: float
    used: Usage = field(default_factory=Usage)

    def check(self, upcoming_tokens: int = 0) -> None:
        if self.used.tokens_in + self.used.tokens_out + upcoming_tokens > self.max_tokens:
            raise BudgetExceeded(f"token budget {self.max_tokens} reached")
        if self.max_usd > 0 and self.used.cost_usd >= self.max_usd:
            raise BudgetExceeded(f"cost budget ${self.max_usd} reached")


def estimate_tokens(messages: list[dict]) -> int:
    return sum(len(m.get("content") or "") for m in messages) // 4 + 50


# Scripted responders let tests, CI and the "paid profile" dry run work with no network.
ScriptFn = Callable[[str, list[dict]], str]
_SCRIPT: ScriptFn | None = None


def set_script(fn: ScriptFn | None) -> None:
    global _SCRIPT
    _SCRIPT = fn


class LLMClient:
    def __init__(self, profile: ModelProfile | None = None, run_id: str | None = None,
                 budget: RunBudget | None = None, http: httpx.AsyncClient | None = None):
        self.profile = profile or model_profile()
        self.run_id = run_id
        self.budget = budget or RunBudget(self.profile.run_budget_tokens, self.profile.run_budget_usd)
        self.http = http

    def _cost(self, model: str, tin: int, tout: int) -> float:
        p = self.profile.prices.get(model)
        if not p:
            return 0.0
        return (tin * p.get("input", 0) + tout * p.get("output", 0)) / 1_000_000

    async def chat(self, role: str, messages: list[dict], *, temperature: float = 0.2,
                   max_tokens: int = 900, json_mode: bool = False) -> str:
        model = self.profile.model_for(role)
        self.budget.check(estimate_tokens(messages) + max_tokens // 4)
        t0 = time.monotonic()
        ok = False
        tin = tout = 0
        try:
            if self.profile.base_url.startswith("scripted://"):
                script = _SCRIPT
                if script is None:                       # offline demo: default deterministic script
                    from desk.llm.scripted import make_script
                    script = make_script("long")
                text = script(role, messages)
                tin, tout = estimate_tokens(messages), len(text) // 4
            else:
                text, tin, tout = await self._http_chat(model, messages, temperature, max_tokens, json_mode)
            ok = True
            return text
        finally:
            cost = self._cost(model, tin, tout)
            self.budget.used.tokens_in += tin
            self.budget.used.tokens_out += tout
            self.budget.used.cost_usd += cost
            try:
                await db.execute(
                    "INSERT INTO llm_calls (run_id, role, model, tokens_in, tokens_out, cost_usd, latency_ms, ok) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    self.run_id, role, model, tin, tout, cost, int((time.monotonic() - t0) * 1000), ok)
            except Exception:  # noqa: BLE001 - metering must never break a run
                logger.exception("could not record llm call")

    async def _http_chat(self, model: str, messages: list[dict], temperature: float, max_tokens: int,
                         json_mode: bool) -> tuple[str, int, int]:
        headers = {"Content-Type": "application/json"}
        key = self.profile.api_key()
        if self.profile.api_key_env and not key:
            raise LLMUnavailable(f"{self.profile.api_key_env} is not set")
        if key:
            headers["Authorization"] = f"Bearer {key}"
        body: dict[str, Any] = {"model": model, "messages": messages, "temperature": temperature,
                                "max_tokens": max_tokens}
        body.update(self.profile.extra_body)
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        client = self.http or httpx.AsyncClient(timeout=90)
        try:
            for attempt in range(5):
                try:
                    r = await client.post(f"{self.profile.base_url}/chat/completions", headers=headers, json=body)
                    if r.status_code == 400:
                        msg = r.text[:600]
                        if "json_validate_failed" in msg and "response_format" in body:
                            # Groq rejected the model's own output as invalid JSON (often: empty content after
                            # long reasoning). Retry without JSON mode and with more room; extract_json and the
                            # schema repair loop handle the rest. (Bug found on the first Groq eval run.)
                            logger.warning("LLM %s: json_validate_failed; retrying without JSON mode", model)
                            body.pop("response_format", None)
                            body["max_tokens"] = min(int(body["max_tokens"]) * 2, 4000)
                            continue
                        if json_mode and "response_format" in msg and "response_format" in body:
                            body.pop("response_format", None)          # model without JSON mode: fall back
                            continue
                        for k in list(self.profile.extra_body):         # provider doesn't know an extra field
                            if k in msg and k in body:
                                body.pop(k)
                                break
                        else:
                            raise LLMUnavailable(f"{model} rejected the request (400): {msg}")
                        continue
                    if 400 < r.status_code < 500 and r.status_code != 429:
                        raise LLMUnavailable(f"{model} returned {r.status_code}: {r.text[:300]}")
                    if r.status_code in (429, 500, 502, 503, 504):
                        wait = float(r.headers.get("retry-after", 2 ** attempt))
                        logger.warning("LLM %s returned %s; retrying in %.1fs", model, r.status_code, wait)
                        await asyncio.sleep(min(wait, 20))
                        continue
                    r.raise_for_status()
                    data = r.json()
                    text = data["choices"][0]["message"].get("content") or ""
                    usage = data.get("usage") or {}
                    return text, int(usage.get("prompt_tokens", estimate_tokens(messages))), \
                        int(usage.get("completion_tokens", len(text) // 4))
                except httpx.TransportError as e:
                    if attempt == 4:
                        raise LLMUnavailable(str(e)) from e
                    await asyncio.sleep(2 ** attempt)
            raise LLMUnavailable(f"{model} kept failing")
        finally:
            if self.http is None:
                await client.aclose()


def extract_json(text: str) -> Any:
    """Pull the first JSON object out of a model reply (handles ```json fences and chatter)."""
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`")
        t = t[t.find("\n") + 1:] if "\n" in t else t
    start = t.find("{")
    if start < 0:
        raise ValueError("no JSON object in reply")
    depth, in_str, esc = 0, False, False
    for i in range(start, len(t)):
        ch = t[i]
        if in_str:
            esc = (ch == "\\" and not esc)
            if ch == '"' and not esc:
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return json.loads(t[start:i + 1])
    raise ValueError("unterminated JSON object")


