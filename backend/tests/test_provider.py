"""LLM provider: Groq-specific failures seen on the first real eval run."""
import json

import httpx
import pytest

from desk.config import model_profile
from desk.llm.provider import LLMClient, LLMUnavailable


def client_with(handler):
    prof = model_profile("free")
    return LLMClient(prof, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_json_validate_failed_retries_without_json_mode(monkeypatch):
    # Regression: gpt-oss on Groq returned 400 json_validate_failed (empty generation) and the eval crashed.
    monkeypatch.setenv("GROQ_API_KEY", "test")
    bodies = []

    def handler(req):
        b = json.loads(req.content); bodies.append(b)
        if "response_format" in b:
            return httpx.Response(400, json={"error": {"code": "json_validate_failed", "failed_generation": ""}})
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"answer": "ok"}'}}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 5}})
    text = await client_with(handler).chat("copilot", [{"role": "user", "content": "hi"}], json_mode=True, max_tokens=700)
    assert json.loads(text) == {"answer": "ok"}
    assert bodies[0]["reasoning_effort"] == "low" and bodies[1]["max_tokens"] == 1400


async def test_other_client_errors_become_llm_unavailable(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test")
    handler = lambda req: httpx.Response(404, json={"error": {"message": "model not found"}})  # noqa: E731
    with pytest.raises(LLMUnavailable, match="404"):
        await client_with(handler).chat("copilot", [{"role": "user", "content": "hi"}])
