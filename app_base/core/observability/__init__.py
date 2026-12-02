"""Request correlation building block P1-P6 (standard section 10), from the reference skeleton.

The single wiring call is `setup_observability(...)`, in `main.py` and in each worker.

| Piece | File |
|---|---|
| P1 incoming id, access line | `request_logging.py` |
| P2 one ContextVar | `context.py` |
| P3 JSON logs on the root logger | `logging.py` (+ `events.py`: `log_event`) |
| P4 `X-Request-ID` on every httpx call | `http_client.py` |
| P5 ids carried by events, worker runs | `async_context.py`, `workers.py` |
| P6 OTLP tracing | `tracing.py` (+ `otlp_logs.py`: logs to DiddiObserve) |
"""

from __future__ import annotations

from fastapi import FastAPI

from app_base.core.observability.async_context import (
    capture_context,
    execution_context,
    pop_context,
    processing_context,
)
from app_base.core.observability.context import (
    bind_request_id,
    get_request_id,
    new_request_id,
    reset_request_id,
    valid_request_id,
)
from app_base.core.observability.events import log_event
from app_base.core.observability.http_client import install_request_id_propagation
from app_base.core.observability.logging import configure_logging, resource_attributes
from app_base.core.observability.otlp_logs import configure_log_export, shutdown_log_export
from app_base.core.observability.request_logging import install_request_middleware
from app_base.core.observability.tracing import configure_tracing, shutdown_tracing
from app_base.core.observability.workers import (
    heartbeat,
    register_worker,
    worker_health,
    worker_iteration,
)


def setup_observability(
    app: FastAPI | None,
    *,
    environment: str,
    component: str = "api",
    log_level: str = "INFO",
) -> None:
    """P4 first (covers every httpx client), then P3 logs, P6 tracing, P1 middleware."""
    install_request_id_propagation()
    resource = {**resource_attributes(), "diddi.component": component}
    configure_logging(log_level, resource)
    configure_log_export(resource)
    configure_tracing(resource, environment)
    if app is not None:
        install_request_middleware(app)


def shutdown_observability() -> None:
    shutdown_log_export()
    shutdown_tracing()


__all__ = [
    "bind_request_id",
    "capture_context",
    "execution_context",
    "get_request_id",
    "heartbeat",
    "log_event",
    "new_request_id",
    "pop_context",
    "processing_context",
    "register_worker",
    "reset_request_id",
    "setup_observability",
    "shutdown_observability",
    "valid_request_id",
    "worker_health",
    "worker_iteration",
]
