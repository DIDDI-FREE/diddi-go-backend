"""P3: one JSON line per log event, on the root logger, for every library (norm §4.1).

`request_id` comes from the context only; `trace_id` / `span_id` from the active span;
absent values are omitted (never "-" or null).

Copied from the reference skeleton. DiddiGo differences:
- the resource carries DiddiGo's full set (`resource_attributes()`, instance id, deployment id);
- `log_event()` (`events.py`) passes its cleaned fields as `diddi_attributes`, kept as is;
- an optional rotating file (`OBSERVABILITY_LOG_FILE`) gets the same lines.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from typing import Any
from uuid import uuid4

from app_base.core.observability.context import get_request_id
from app_base.core.observability.tracing import current_trace_fields
from app_base.core.settings import settings

SCHEMA_VERSION = "1.0.0"
MAX_LINE_BYTES = 64 * 1024
HANDLER_NAME = "diddigo.json"
FILE_HANDLER_NAME = "diddigo.json.file"
_INSTANCE_ID = settings.service_instance_id or str(uuid4())
_LEVELS = {"WARNING": "warn", "CRITICAL": "fatal"}
_ATTRIBUTE_FIELDS = {
    "method": "http.request.method",
    "route": "http.route",
    "status_code": "http.response.status_code",
    "duration_ms": "duration_ms",
    "error_code": "error.code",
    "job_type": "job.type",
}
_SECRET = re.compile(
    r"(?i)(bearer\s+[A-Za-z0-9._~+/=-]+|"
    r"(password|secret|token|api[_-]?key|authorization)[\"']?\s*[:=]\s*[\"']?(?:bearer\s+)?[^\s,\"'}]+)"
)


def resource_attributes() -> dict[str, str]:
    return {
        "service.namespace": "diddi",
        "service.name": "diddigo",
        "service.version": settings.service_version,
        "service.instance.id": _INSTANCE_ID,
        "deployment.environment.name": settings.environment,
        "diddi.deployment.id": settings.diddi_deployment_id,
        "diddi.component": settings.diddi_component,
        "diddi.observability.version": "1.1.3",
    }


def redact(text: str) -> str:
    return _SECRET.sub("[REDACTED]", text)


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


class JsonFormatter(logging.Formatter):
    def __init__(self, resource: dict[str, str] | None = None) -> None:
        super().__init__()
        self.resource = resource or resource_attributes()

    def payload(self, record: logging.LogRecord) -> dict[str, Any]:
        attributes: dict[str, Any] = {}
        for field, target in _ATTRIBUTE_FIELDS.items():
            value = getattr(record, field, None)
            if value is not None:
                attributes[target] = value
        extra = getattr(record, "diddi_attributes", None)
        if isinstance(extra, dict):
            attributes.update(extra)
        elif getattr(record, "event", None) is None:
            attributes["logger"] = record.name
        if record.exc_info:
            exc_type, exc, _ = record.exc_info
            attributes["error.type"] = exc_type.__name__ if exc_type else "Exception"
            attributes["error.message"] = redact(str(exc))
            attributes["error.stack"] = _truncate(
                redact(self.formatException(record.exc_info)), 8 * 1024
            )
        timestamp = datetime.fromtimestamp(record.created, UTC)
        payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "timestamp": timestamp.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": _LEVELS.get(record.levelname, record.levelname.lower()),
            "event": getattr(record, "event", None) or "log.unclassified",
            "message": _truncate(redact(record.getMessage()), 4 * 1024),
            "resource": self.resource,
            "attributes": attributes,
        }
        request_id = getattr(record, "diddi_request_id", None) or get_request_id()
        if request_id:
            payload["request_id"] = request_id
        payload.update(current_trace_fields())
        return payload

    def format(self, record: logging.LogRecord) -> str:
        try:
            encoded = json.dumps(
                self.payload(record), ensure_ascii=False, default=str, separators=(",", ":")
            )
        except Exception:  # logging never breaks business code
            encoded = json.dumps({"level": "error", "event": "log.serialization_failed"})
        if len(encoded.encode("utf-8")) > MAX_LINE_BYTES:
            encoded = json.dumps({"level": "warn", "event": "log.truncated"})
        return encoded


def configure_logging(level: str, resource: dict[str, str] | None = None) -> None:
    """One root handler; uvicorn's access log off (the middleware writes the access line)."""
    formatter = JsonFormatter(resource)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    handler.set_name(HANDLER_NAME)
    root = logging.getLogger()
    # Replace our own handlers (idempotent); leave other handlers (e.g. pytest's) alone.
    kept = [h for h in root.handlers if h.get_name() not in {HANDLER_NAME, FILE_HANDLER_NAME}]
    root.handlers = [*kept, handler]
    if settings.observability_log_file:
        file_handler = RotatingFileHandler(
            settings.observability_log_file,
            maxBytes=settings.observability_log_max_bytes,
            backupCount=settings.observability_log_backup_count,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        file_handler.set_name(FILE_HANDLER_NAME)
        root.addHandler(file_handler)
    root.setLevel(level.upper())
    access = logging.getLogger("uvicorn.access")
    access.handlers = []
    access.propagate = False
    access.disabled = True
    for name in ("uvicorn", "uvicorn.error"):
        logging.getLogger(name).handlers = []
        logging.getLogger(name).propagate = True
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
