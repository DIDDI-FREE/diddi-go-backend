from __future__ import annotations

import json
import logging
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app_base.core.metrics import normalize_path, render_prometheus, reset_metrics
from app_base.core.observability import bind_request_id, log_event, reset_request_id
from app_base.core.observability.logging import JsonFormatter
from app_base.core.observability.request_logging import install_request_middleware
from app_base.main import app

pytestmark = pytest.mark.unit


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.setFormatter(JsonFormatter({"service.name": "diddigo"}))
        self.lines: list[dict] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(json.loads(self.format(record)))


def _capture(name: str) -> tuple[logging.Logger, _Lines]:
    handler = _Lines()
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)  # other tests may leave the root logger at WARN (alembic.ini)
    logger.addHandler(handler)
    return logger, handler


def test_log_event_emits_json_with_bound_request_id() -> None:
    reset_metrics()
    request_id = "req-test-123"
    user_id = uuid4()
    logger, handler = _capture("diddigo")
    token = bind_request_id(request_id)
    try:
        log_event("ride.test_event", user_id=user_id, nested={"ok": True})
    finally:
        reset_request_id(token)
        logger.removeHandler(handler)

    payload = handler.lines[-1]
    assert payload["event"] == "ride.test_event"
    assert payload["request_id"] == request_id
    assert payload["attributes"]["user_id"] == str(user_id)
    assert payload["attributes"]["nested"] == {"ok": True}
    metrics = render_prometheus()
    assert 'diddigo_business_events_total{event="ride.test_event"} 1' in metrics


def test_request_logging_middleware_adds_request_id_header() -> None:
    reset_metrics()
    small = FastAPI()

    @small.get("/v1/test")
    async def ok() -> dict:
        return {"ok": True}

    install_request_middleware(small)
    logger, handler = _capture("diddigo.http")
    try:
        response = TestClient(small).get(
            "/v1/test?token=secret&q=abc", headers={"X-Request-ID": "req-client-1"}
        )
    finally:
        logger.removeHandler(handler)

    assert response.headers["X-Request-ID"] == "req-client-1"
    payload = handler.lines[-1]
    assert payload["event"] == "http.request.completed"
    assert payload["request_id"] == "req-client-1"
    assert payload["attributes"]["http.route"] == "/v1/test"
    assert "secret" not in json.dumps(payload)
    metrics = render_prometheus()
    assert 'diddi_http_server_requests_total{method="GET",route="/v1/test",status_code="200"} 1' in metrics


def test_metrics_endpoint_exposes_prometheus_text(monkeypatch) -> None:
    reset_metrics()
    log_event("ride.created", status="requested", payment_method="cash")

    monkeypatch.setattr("app_base.main.settings.observability_metrics_token", "test-token")
    response = TestClient(app).get("/metrics", headers={"Authorization": "Bearer test-token"})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert 'diddigo_business_events_total{event="ride.created",payment_method="cash",status="requested"} 1' in (
        response.text
    )


def test_metrics_endpoint_requires_dedicated_bearer_token(monkeypatch) -> None:
    monkeypatch.setattr("app_base.main.settings.observability_metrics_token", "test-token")
    client = TestClient(app)
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_metrics_endpoint_is_closed_when_token_is_not_configured(monkeypatch) -> None:
    monkeypatch.setattr("app_base.main.settings.observability_metrics_token", None)
    assert TestClient(app).get("/metrics").status_code == 503


def test_metrics_normalize_uuid_path_labels() -> None:
    assert normalize_path("/v1/rides/17dd4635-02fb-4775-8bf1-d3686a959f39") == "/v1/rides/:uuid"
