"""P4: every httpx client sends `X-Request-ID`, tracing on or off.

Every response of 400 or more is also logged here (`http.client.error_response`), whoever the
provider is (DiddiPay, DiddiRewards, DiddiMap, DiddiFreeID, FCM, SMS, WhatsApp, Loki...): status,
host, path, duration and the start of the body, so a bare "status=400" is never all we know.

The hook is installed on the `send` method of `httpx.Client` / `httpx.AsyncClient`, so it
also covers clients created before `install_request_id_propagation()` ran (module-level
clients). `traceparent` is added by the httpx instrumentation when tracing is on.
"""

from __future__ import annotations

import json
import time
from typing import Any

import httpx

from app_base.core.observability.context import get_request_id, new_request_id
from app_base.core.observability.events import log_event
from app_base.core.observability.logging import redact

_MARK = "_diddi_request_id_hook"
MAX_BODY_CHARS = 1000
# Hosts whose error text repeats what we sent (a device token): status and path only, never the body.
BODY_NEVER_LOGGED_HOSTS = frozenset({"fcm.googleapis.com"})
# Validation errors copy the sent values back under these keys.
_ECHO_KEYS = frozenset({"input", "ctx"})


def _propagate_to(url: httpx.URL) -> bool:
    """Decision D9: send the ids to every host for now. A later allow-list of internal
    DIDDI hosts goes here, in this one place."""
    return True


def add_request_id_header(request: httpx.Request) -> None:
    """Keep a header the caller set; else the bound id; else a fresh id."""
    if "x-request-id" in request.headers or not _propagate_to(request.url):
        return
    request.headers["X-Request-ID"] = get_request_id() or new_request_id()


def _redact_leaves(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {
            key: "[REDACTED]" if key in _ECHO_KEYS else _redact_leaves(item) for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_leaves(item) for item in value[:20]]
    return value


def _body_for_log(response: httpx.Response) -> Any:
    """The start of the answer, safe to write: a JSON object keeps its shape (`log_event` hides the
    values of sensitive keys such as token, phone, email), any other text goes through `redact`
    and is cut. None when the body was not read (a stream)."""
    raw = getattr(response, "_content", None)
    if raw is None:
        return None
    text = raw.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        clipped = {key: value for key, value in list(parsed.items())[:20]}
        if len(json.dumps(clipped, default=str)) <= MAX_BODY_CHARS:
            return _redact_leaves(clipped)
    cleaned = redact(text)
    return cleaned if len(cleaned) <= MAX_BODY_CHARS else cleaned[:MAX_BODY_CHARS] + "..."


def _in_process(client: Any) -> bool:
    """FastAPI's TestClient and ASGI transports call our own app in memory: not a provider."""
    return type(getattr(client, "_transport", None)).__name__ in {"_TestClientTransport", "ASGITransport"}


def log_error_response(
    request: httpx.Request, response: httpx.Response, started: float, client: Any = None,
) -> None:
    """One line for a response of 400 or more. Logging never breaks the call."""
    status = response.status_code
    if status < 400 or _in_process(client):
        return
    try:
        level = "error" if status >= 500 else ("info" if status == 404 else "warning")
        log_event(
            "http.client.error_response",
            level=level,
            message=f"{request.method} {request.url.host}{request.url.path} -> {status}",
            method=request.method,
            host=request.url.host,
            path=request.url.path,
            status_code=status,
            duration_ms=round((time.perf_counter() - started) * 1000),
            provider_request_id=response.headers.get("x-request-id") or response.headers.get("x-correlation-id"),
            response_body=(
                "[not logged: this provider repeats what we sent]"
                if request.url.host in BODY_NEVER_LOGGED_HOSTS
                else _body_for_log(response)
            ),
        )
    except Exception:  # noqa: BLE001 - a log must never turn an answer into an error
        return


def install_request_id_propagation() -> None:
    """Idempotent: patch `send` once per class."""
    if getattr(httpx.Client, _MARK, False):
        return
    sync_send = httpx.Client.send
    async_send = httpx.AsyncClient.send

    def send(self: httpx.Client, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        add_request_id_header(request)
        started = time.perf_counter()
        response = sync_send(self, request, **kwargs)
        log_error_response(request, response, started, self)
        return response

    async def asend(
        self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any
    ) -> httpx.Response:
        add_request_id_header(request)
        started = time.perf_counter()
        response = await async_send(self, request, **kwargs)
        log_error_response(request, response, started, self)
        return response

    httpx.Client.send = send  # type: ignore[method-assign]
    httpx.AsyncClient.send = asend  # type: ignore[method-assign]
    setattr(httpx.Client, _MARK, True)
