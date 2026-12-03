"""OTLP log export to DiddiObserve (DiddiGo extra, not in the reference skeleton).

On when `OTEL_LOGS_ENABLED=true` and `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT` is set. The handler sits
on the root logger, next to the JSON stdout handler, and sends the same body (same ids). An
export problem is counted as a dropped log, never raised.
"""

from __future__ import annotations

import logging

from app_base.core.metrics import record_telemetry_drop
from app_base.core.observability.logging import JsonFormatter
from app_base.core.observability.tracing import exporter_tls_kwargs, otlp_headers
from app_base.core.settings import settings

HANDLER_NAME = "diddigo.otlp"
_provider = None


class OTelLogHandler(logging.Handler):
    """Non-blocking bridge from the JSON log body to OTLP logs."""

    def __init__(self, provider, resource: dict[str, str] | None = None) -> None:
        super().__init__()
        self._logger = provider.get_logger("diddigo")
        self._formatter = JsonFormatter(resource)
        self.set_name(HANDLER_NAME)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            from opentelemetry._logs import SeverityNumber

            body = self._formatter.payload(record)
            severity_name = "WARN" if record.levelname.upper() == "WARNING" else record.levelname.upper()
            severity = getattr(SeverityNumber, severity_name, SeverityNumber.INFO)
            self._logger.emit(body=body, severity_number=severity, severity_text=body["level"])
        except Exception:
            record_telemetry_drop("logs", "export_error")


def install_otel_log_handler(provider, resource: dict[str, str] | None = None) -> None:
    """Exactly one OTLP handler on the root logger (idempotent)."""
    root = logging.getLogger()
    root.handlers = [h for h in root.handlers if h.get_name() != HANDLER_NAME]
    root.addHandler(OTelLogHandler(provider, resource))


def configure_log_export(resource: dict[str, str]) -> None:
    global _provider
    if _provider is not None:
        return
    if not settings.otel_logs_enabled or not settings.otel_exporter_otlp_logs_endpoint:
        return
    try:
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
        from opentelemetry.sdk._logs import LoggerProvider
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
        from opentelemetry.sdk.resources import Resource

        provider = LoggerProvider(resource=Resource.create(resource))
        exporter = OTLPLogExporter(
            endpoint=settings.otel_exporter_otlp_logs_endpoint,
            headers=otlp_headers(),
            timeout=settings.otel_export_timeout_seconds,
            **exporter_tls_kwargs(),
        )
        provider.add_log_record_processor(
            BatchLogRecordProcessor(
                exporter,
                max_queue_size=settings.otel_max_queue_size,
                schedule_delay_millis=settings.otel_schedule_delay_ms,
                export_timeout_millis=int(settings.otel_export_timeout_seconds * 1000),
            )
        )
        install_otel_log_handler(provider, resource)
        _provider = provider
    except Exception:  # collector configuration never prevents the API from starting
        _provider = None


def shutdown_log_export() -> None:
    global _provider
    if _provider is not None:
        try:
            _provider.shutdown()
        except Exception:
            record_telemetry_drop("logs", "export_error")
        _provider = None
