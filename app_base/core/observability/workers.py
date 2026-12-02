"""Worker runs: one execution id per run (P5) and bounded worker health (DiddiGo extra).

`worker_iteration("<job>")` wraps one run of a background loop: it binds a fresh execution id
(`<job>-<16 hex>`) and opens a root span (`execution_context`), then records the heartbeat
read by `/ready` when the run ends without error.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager

from opentelemetry import trace

from app_base.core.metrics import set_value
from app_base.core.observability.async_context import execution_context

_WORKERS: dict[str, float] = {}
_WORKER_ENABLED: dict[str, bool] = {}


@contextmanager
def worker_iteration(worker_type: str) -> Iterator[str]:
    with execution_context(worker_type) as execution_id:
        try:
            yield execution_id
        except Exception:
            trace.get_current_span().set_status(trace.StatusCode.ERROR)
            raise
    heartbeat(worker_type)


def register_worker(worker_type: str, enabled: bool = True) -> None:
    _WORKER_ENABLED[worker_type] = enabled
    if enabled:
        set_value("diddi_worker_heartbeat_timestamp_seconds", 0, {"worker_type": worker_type})


def heartbeat(worker_type: str) -> None:
    now = time.time()
    _WORKERS[worker_type] = now
    set_value("diddi_worker_heartbeat_timestamp_seconds", now, {"worker_type": worker_type})


def worker_health(max_age_seconds: int = 120) -> dict[str, str]:
    now = time.time()
    return {
        name: ("ok" if not enabled or now - _WORKERS.get(name, 0) <= max_age_seconds else "stale")
        for name, enabled in _WORKER_ENABLED.items()
    }
