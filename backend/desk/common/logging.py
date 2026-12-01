"""Structured JSON logs. Every line carries the active network, and run/order ids when known."""
from __future__ import annotations

import contextvars
import json
import logging
import re
import sys
import time

run_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("run_id", default=None)
order_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("order_id", default=None)

# Anything that looks like a secret is masked before it is written.
_SECRET_RE = re.compile(r"(0x[0-9a-fA-F]{40,}|gsk_[A-Za-z0-9]{10,}|sk-[A-Za-z0-9\-_]{10,}|[0-9a-fA-F]{64,})")


def redact(text: str) -> str:
    return _SECRET_RE.sub("[REDACTED]", text)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        from desk.config import settings  # late import avoids cycles

        payload = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "network": settings().network_profile,
            "run_id": run_id_var.get(),
            "order_id": order_id_var.get(),
            "msg": redact(record.getMessage()),
        }
        extra = getattr(record, "extra", None)
        if extra:
            payload.update({k: (redact(v) if isinstance(v, str) else v) for k, v in extra.items()})
        if record.exc_info:
            payload["exc"] = redact(self.formatException(record.exc_info))
        return json.dumps(payload, default=str)


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    for noisy in ("httpx", "httpcore", "websockets", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def log(logger: logging.Logger, level: int, msg: str, **fields) -> None:
    logger.log(level, msg, extra={"extra": fields})
