"""Structured output that survives weak models.

1. Ask for JSON that matches a Pydantic schema (schema shown in the prompt).
2. Parse + validate. On failure, send the exact validation error back and ask for a fix
   ("repair"), up to `retries` times.
3. If it still fails, raise SchemaFailure (the pipeline turns that into a clean failure
   or a safe default such as "no trade").
"""
from __future__ import annotations

import json
import logging
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from desk.llm.provider import LLMClient, extract_json

logger = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)


class SchemaFailure(Exception):
    pass


def schema_hint(model: type[BaseModel]) -> str:
    schema = model.model_json_schema()
    return json.dumps(schema, separators=(",", ":"))[:3500]


async def call_structured(llm: LLMClient, role: str, system: str, user: str, model: type[T], *,
                          retries: int = 2, temperature: float = 0.2) -> tuple[T, int]:
    messages = [
        {"role": "system", "content": system + "\n\nReply with ONE JSON object only, no prose, matching this JSON schema:\n"
                                       + schema_hint(model)},
        {"role": "user", "content": user},
    ]
    last_err = ""
    for attempt in range(retries + 1):
        text = await llm.chat(role, messages, temperature=temperature, json_mode=True)
        try:
            obj = model.model_validate(extract_json(text))
            return obj, attempt + 1
        except (ValueError, ValidationError) as e:
            last_err = str(e)[:1200]
            logger.info("schema repair for %s (attempt %d): %s", role, attempt + 1, last_err[:200])
            messages = messages + [
                {"role": "assistant", "content": text[:4000]},
                {"role": "user", "content": "That reply did not match the schema. Error:\n" + last_err +
                 "\nReturn the corrected JSON object only."},
            ]
    raise SchemaFailure(f"{role}: {last_err}")
