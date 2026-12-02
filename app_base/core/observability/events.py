"""`log_event()`: DiddiGo's structured business log line (kept API, used by every module).

The line goes through the root JSON formatter (`logging.py`), so it gets the same
`request_id` / `trace_id` / `span_id` as every other line. Sensitive field names are redacted
here, before the record exists. Each event also feeds the business metrics.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any
from uuid import UUID

from app_base.core.metrics import record_business_event
from app_base.core.observability.context import get_request_id, valid_request_id

LOGGER_NAME = "diddigo"
_logger = logging.getLogger(LOGGER_NAME)
_SENSITIVE = re.compile(
    r"(token|secret|password|passwd|cookie|authorization|api[_-]?key|signature|private[_-]?key"
    r"|phone|email|ip_address|client_ip|signed_url)",
    re.I,
)


def log_event(
    event: str, *, level: str = "info", message: str | None = None, **fields: Any
) -> None:
    """One JSON line. A `request_id=` field is used as the line's request id only when it is a
    valid id (`[A-Za-z0-9._-]{1,128}`); otherwise the bound request id is used."""
    explicit = valid_request_id(fields.pop("request_id", None))
    attributes = {key: _clean(key, value) for key, value in fields.items()}
    levelno = getattr(logging, level.upper(), logging.INFO)
    record_business_event(
        event,
        {
            "event": event,
            "level": level.lower(),
            "attributes": attributes,
            "request_id": explicit or get_request_id(),
        },
    )
    _logger.log(
        levelno,
        message or event,
        extra={"event": event, "diddi_attributes": attributes, "diddi_request_id": explicit},
    )


def _clean(key: str, value: Any) -> Any:
    return "[REDACTED]" if _SENSITIVE.search(key) else _json_safe(value)


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(k): _clean(str(k), v) for k, v in value.items()}
    if isinstance(value, list | tuple | set):
        return [_json_safe(v) for v in value]
    return str(value)
