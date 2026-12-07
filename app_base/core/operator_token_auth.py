"""Bearer-token access for the FISSA operator entry point (ticket 281).

FISSA (DGTTC price comparison) is a machine, not a user: no login, no shadow user, no DB, no
DiddiFreeID call. It sends one static Bearer token. Only SHA-256 hashes of that token are
configured (`FISSA_TOKEN_SHA256`, one or two comma-separated so the token can be rotated).

Two dependencies, used in this order by the route:
  1. `require_fissa_operator`: the token is valid and the entry point is switched on.
  2. `enforce_fissa_rate_limit`: at most `FISSA_RATE_LIMIT_RPS` calls per second.

Missing, wrong and disabled all answer the same 401, so nothing is learned from the answer.
The token is never logged.
"""

from __future__ import annotations

import hashlib
import hmac
import time

from fastapi import Depends, Header, Request
from redis.asyncio import Redis

from app_base.core.errors import ApiError
from app_base.core.observability import log_event
from app_base.core.redis import get_redis
from app_base.core.settings import settings

_RATE_KEY_PREFIX = "fissa:rl:"


def _configured_hashes() -> list[str]:
    return [item.strip().lower() for item in settings.fissa_token_sha256.split(",") if item.strip()]


def token_matches(token: str, hashes: list[str]) -> bool:
    """Constant-time check of a token against the configured hashes (all are always compared)."""
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    matched = False
    for expected in hashes:
        if hmac.compare_digest(digest, expected):
            matched = True
    return matched


def _unauthorized(request: Request, reason: str) -> ApiError:
    log_event(
        "fissa.auth.denied",
        level="warning",
        reason=reason,
        method=request.method,
        path=request.url.path,
    )
    return ApiError(401, "FISSA_UNAUTHORIZED", "Authentification requise.")


async def require_fissa_operator(
    request: Request,
    authorization: str | None = Header(default=None),
) -> None:
    hashes = _configured_hashes()
    if not settings.fissa_enabled or not hashes:
        raise _unauthorized(request, "disabled")
    scheme, _, token = (authorization or "").partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        raise _unauthorized(request, "missing_token")
    if not token_matches(token, hashes):
        raise _unauthorized(request, "bad_token")


async def enforce_fissa_rate_limit(
    request: Request,
    _operator: None = Depends(require_fissa_operator),
    redis: Redis = Depends(get_redis),
) -> None:
    """One Redis counter per calendar second. Read-only route: if Redis is down, let the call pass."""
    window = int(time.time())
    key = f"{_RATE_KEY_PREFIX}{window}"
    try:
        pipe = redis.pipeline()
        pipe.incr(key)
        pipe.expire(key, 3)
        count, _ = await pipe.execute()
    except Exception as exc:  # noqa: BLE001 - never block FISSA because the counter is unavailable
        log_event(
            "fissa.rate_limit.unavailable",
            level="warning",
            exception_type=type(exc).__name__,
            path=request.url.path,
        )
        return
    if int(count) > settings.fissa_rate_limit_rps:
        log_event("fissa.rate_limit.exceeded", level="warning", limit_rps=settings.fissa_rate_limit_rps)
        raise ApiError(
            429,
            "FISSA_RATE_LIMITED",
            "Trop de requetes.",
            {"retry_after_seconds": 1, "limit_rps": settings.fissa_rate_limit_rps},
        )
