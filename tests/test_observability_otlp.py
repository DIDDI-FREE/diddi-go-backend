from __future__ import annotations

import logging
import logging.config
from copy import deepcopy

import pytest
from uvicorn.config import LOGGING_CONFIG

from app_base.core.observability.context import bind_request_id, reset_request_id
from app_base.core.observability.logging import configure_logging
from app_base.core.observability.otlp_logs import HANDLER_NAME, OTelLogHandler, install_otel_log_handler
from app_base.core.settings import Settings

pytestmark = pytest.mark.unit


def test_diddigo_onboarding_variable_contract_is_supported() -> None:
    configured = Settings(
        ENVIRONMENT="staging",
        DEPLOYMENT_ID="diddigo-staging",
        METRICS_BEARER_TOKEN="synthetic-metrics-token",
        OTEL_EXPORTER_OTLP_ENDPOINT="http://collector/otlp/diddigo",
        OTEL_EXPORTER_OTLP_LOGS_ENDPOINT="http://collector/otlp/diddigo/v1/logs",
        OTEL_LOGS_ENABLED=True,
    )

    assert configured.environment == "staging"
    assert configured.diddi_deployment_id == "diddigo-staging"
    assert configured.observability_metrics_token == "synthetic-metrics-token"
    assert configured.otel_logs_enabled is True


class _FakeLogger:
    def __init__(self) -> None:
        self.emitted: list[dict] = []

    def emit(self, **kwargs) -> None:
        self.emitted.append(kwargs)


class _FakeProvider:
    def __init__(self) -> None:
        self.logger = _FakeLogger()

    def get_logger(self, _name: str) -> _FakeLogger:
        return self.logger


def test_otlp_log_handler_forwards_the_json_body_with_ids() -> None:
    provider = _FakeProvider()
    handler = OTelLogHandler(provider, {"service.name": "diddigo"})
    record = logging.LogRecord("diddigo", logging.WARNING, __file__, 1, "synthetic", (), None)
    record.event = "synthetic"
    record.diddi_attributes = {"ok": True}
    token = bind_request_id("otlp-1")
    try:
        handler.emit(record)
    finally:
        reset_request_id(token)

    body = provider.logger.emitted[-1]["body"]
    assert body["event"] == "synthetic"
    assert body["attributes"] == {"ok": True}
    assert body["request_id"] == "otlp-1"
    assert body["level"] == "warn"


def test_uvicorn_error_reaches_one_otlp_handler_without_duplicates() -> None:
    # Uvicorn configures its loggers before the app is imported; our setup takes them over.
    logging.config.dictConfig(deepcopy(LOGGING_CONFIG))
    configure_logging("INFO", {"service.name": "diddigo"})
    provider = _FakeProvider()

    install_otel_log_handler(provider)
    install_otel_log_handler(provider)
    root = logging.getLogger()
    otlp_handlers = [h for h in root.handlers if h.get_name() == HANDLER_NAME]

    logging.getLogger("uvicorn.error").info("server started")

    assert len(otlp_handlers) == 1
    assert len(provider.logger.emitted) == 1
    assert provider.logger.emitted[0]["body"]["message"] == "server started"
    root.removeHandler(otlp_handlers[0])
