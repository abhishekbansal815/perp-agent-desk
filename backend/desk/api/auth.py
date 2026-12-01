"""Access control.

- One login (username/password from env) -> a signed JWT in an httpOnly cookie. Every endpoint
  except /api/login and /api/health requires it, so NO write endpoint is open.
- Operator actions (network switch, mainnet unlock) additionally require the operator token in an
  `X-Operator-Token` header. The chat has no way to send it.
Roles (viewer / trader / admin) are described in DECISIONS.md as the next step.
"""
from __future__ import annotations

import hmac
import time

import jwt
from fastapi import Cookie, Header, HTTPException

from desk.config import settings

COOKIE = "desk_session"


def issue(username: str) -> str:
    return jwt.encode({"sub": username, "role": "trader", "exp": int(time.time()) + 12 * 3600},
                      settings().jwt_secret, algorithm="HS256")


def check_password(username: str, password: str) -> bool:
    s = settings()
    return hmac.compare_digest(username, s.desk_username) and hmac.compare_digest(password, s.desk_password)


async def require_user(desk_session: str | None = Cookie(default=None)) -> dict:
    if not desk_session:
        raise HTTPException(401, "login required")
    try:
        return jwt.decode(desk_session, settings().jwt_secret, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(401, "session expired")


async def require_operator(x_operator_token: str | None = Header(default=None)) -> str:
    if not x_operator_token or not hmac.compare_digest(x_operator_token, settings().operator_token):
        raise HTTPException(403, "operator token required")
    return "operator"
