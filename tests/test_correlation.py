"""Request correlation P1-P6 (standard section 10). The 16 cases every repo keeps (ticket 179).

Copied from the reference skeleton (`coord/standards/reference/service-skeleton`), adapted to
DiddiGo: its real app, routes and settings. Synthetic: no database, no network. Tracing uses
an in-memory exporter.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app_base.core.observability import log_event, tracing
from app_base.core.observability.async_context import (
    CONTEXT_KEY,
    capture_context,
    execution_context,
    pop_context,
    processing_context,
)
from app_base.core.observability.context import bind_request_id, get_request_id, reset_request_id
from app_base.core.observability.http_client import install_request_id_propagation
from app_base.core.observability.logging import JsonFormatter, configure_logging
from app_base.core.observability.request_logging import install_request_middleware

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
VALID_TRACEPARENT = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"


@pytest.fixture(scope="module")
def exporter() -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    tracing.configure_tracing({"service.name": "diddigo-test"}, "test", exporter=exporter)
    return exporter


@pytest.fixture
def provider(exporter: InMemorySpanExporter) -> Iterator[TracerProvider]:
    exporter.clear()
    provider = tracing._provider
    assert provider is not None
    yield provider


class _Lines(logging.Handler):
    """Formats at emit time, inside the request, like the real handler."""

    def __init__(self) -> None:
        super().__init__()
        self.setFormatter(JsonFormatter({"service.name": "diddigo"}))
        self.lines: list[dict] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(json.loads(self.format(record)))


def _capture(logger_name: str) -> Iterator[list[dict]]:
    """Own level: other tests may leave the root logger at WARN (alembic.ini, in-process)."""
    handler = _Lines()
    logger = logging.getLogger(logger_name)
    previous = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    yield handler.lines
    logger.removeHandler(handler)
    logger.setLevel(previous)


@pytest.fixture
def http_lines() -> Iterator[list[dict]]:
    yield from _capture("diddigo.http")


@pytest.fixture
def event_lines() -> Iterator[list[dict]]:
    yield from _capture("diddigo")


@pytest.fixture(scope="module")
def client() -> TestClient:
    from app_base.main import app

    return TestClient(app, raise_server_exceptions=False)


def _small_app() -> FastAPI:
    app = FastAPI()

    @app.get("/echo")
    async def echo() -> dict[str, str | None]:
        await asyncio.sleep(0.01)
        return {"request_id": get_request_id()}

    @app.get("/items/{item_id}")
    async def item(item_id: str) -> dict[str, str]:
        return {"item_id": item_id}

    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError("crash")

    install_request_middleware(app)
    return app


# 1-4: incoming id ------------------------------------------------------------------------


def test_01_valid_id_is_kept_and_echoed(client: TestClient) -> None:
    response = client.get("/health", headers={"X-Request-ID": "req_abc.123-x"})
    assert response.headers["X-Request-ID"] == "req_abc.123-x"


def test_02_bad_id_is_replaced_never_swapped_for_the_alias(client: TestClient) -> None:
    response = client.get("/health", headers={"X-Request-ID": "bad id!", "X-Correlation-ID": "alias-1"})
    assert response.headers["X-Request-ID"] not in {"bad id!", "alias-1"}


def _raw_get(app: FastAPI, headers: dict[str, str]) -> dict[str, str]:
    """Call the ASGI app directly: an httpx test client would get X-Request-ID from P4."""
    sent: list[dict] = []
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/echo",
        "raw_path": b"/echo",
        "query_string": b"",
        "root_path": "",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "server": ("test", 80),
        "client": ("test", 1),
    }

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    return {k.decode().lower(): v.decode() for k, v in start["headers"]}


def test_03_alias_only_when_request_id_is_absent() -> None:
    assert _raw_get(_small_app(), {"X-Correlation-ID": "alias-1"})["x-request-id"] == "alias-1"


def test_04_id_generated_when_absent() -> None:
    assert len(_raw_get(_small_app(), {})["x-request-id"]) == 36


# 5-7: crash 500, access line, log fields -------------------------------------------------


def test_05_crash_500_carries_the_header_small_app_and_real_app(client: TestClient) -> None:
    small = TestClient(_small_app(), raise_server_exceptions=False)
    response = small.get("/boom", headers={"X-Request-ID": "crash-1"})
    assert (response.status_code, response.headers["X-Request-ID"]) == (500, "crash-1")

    app = client.app
    assert isinstance(app, FastAPI)
    path = f"/test-crash-{uuid4().hex}"

    @app.get(path)
    def crash() -> None:
        raise RuntimeError("crash")

    response = client.get(path, headers={"X-Request-ID": "crash-2"})
    assert response.status_code == 500
    assert response.headers["X-Request-ID"] == "crash-2"
    assert response.json()["error"]["request_id"] == "crash-2"


def test_06_access_line_has_standard_names_route_template_and_failed_on_500(
    http_lines: list[dict],
) -> None:
    small = TestClient(_small_app(), raise_server_exceptions=False)
    small.get("/items/abc")
    line = http_lines[-1]
    assert line["event"] == "http.request.completed"
    assert line["attributes"]["http.route"] == "/items/{item_id}"
    assert line["attributes"]["http.request.method"] == "GET"
    assert line["attributes"]["http.response.status_code"] == 200
    assert "duration_ms" in line["attributes"]

    small.get("/boom")
    assert http_lines[-1]["event"] == "http.request.failed"
    assert http_lines[-1]["level"] == "error"


def test_07_log_line_carries_ids_and_omits_absent_ones(
    provider: TracerProvider, client: TestClient, http_lines: list[dict], event_lines: list[dict]
) -> None:
    client.get("/health", headers={"X-Request-ID": "log-1"})
    line = http_lines[-1]
    assert line["request_id"] == "log-1"
    assert len(line["trace_id"]) == 32

    record = logging.LogRecord("x", logging.INFO, __file__, 1, "outside", None, None)
    outside = json.loads(JsonFormatter({}).format(record))
    assert "request_id" not in outside and "trace_id" not in outside

    # DiddiGo's log_event: same ids, its fields kept, sensitive names redacted.
    token = bind_request_id("evt-log-1")
    try:
        log_event("ride.test.logged", ride_id="r1", phone="+225000")
    finally:
        reset_request_id(token)
    logged = event_lines[-1]
    assert logged["event"] == "ride.test.logged"
    assert logged["request_id"] == "evt-log-1"
    assert logged["attributes"] == {"ride_id": "r1", "phone": "[REDACTED]"}


# 8-10: outgoing calls ------------------------------------------------------------------


def _capturing_transport(seen: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    return httpx.MockTransport(handler)


def test_08_outgoing_sync_and_async_calls_carry_the_id_without_a_span() -> None:
    install_request_id_propagation()
    seen: list[httpx.Request] = []
    token = bind_request_id("out-1")
    try:
        httpx.Client(transport=_capturing_transport(seen)).get("https://other.example/a")

        async def call() -> None:
            async with httpx.AsyncClient(transport=_capturing_transport(seen)) as async_client:
                await async_client.get("https://other.example/b")

        asyncio.run(call())
    finally:
        reset_request_id(token)
    assert [request.headers["X-Request-ID"] for request in seen] == ["out-1", "out-1"]

    seen.clear()
    httpx.Client(transport=_capturing_transport(seen)).get("https://other.example/c")
    assert len(seen[0].headers["X-Request-ID"]) == 36  # nothing bound: a fresh id


def test_09_header_set_by_the_caller_is_kept() -> None:
    install_request_id_propagation()
    seen: list[httpx.Request] = []
    token = bind_request_id("bound-1")
    try:
        httpx.Client(transport=_capturing_transport(seen)).get(
            "https://other.example", headers={"X-Request-ID": "caller-1"}
        )
    finally:
        reset_request_id(token)
    assert seen[0].headers["X-Request-ID"] == "caller-1"


def test_10_outgoing_traceparent_follows_the_active_span(provider: TracerProvider) -> None:
    seen: list[httpx.Request] = []
    http_client = httpx.Client(transport=_capturing_transport(seen))
    HTTPXClientInstrumentor.instrument_client(http_client, tracer_provider=provider)
    with trace.get_tracer("test").start_as_current_span("parent") as span:
        http_client.get("https://other.example")
        trace_id = format(span.get_span_context().trace_id, "032x")
    assert seen[0].headers["traceparent"].split("-")[1] == trace_id


# 11-12: async work -----------------------------------------------------------------------


def test_11_capture_strip_restore_and_reset(provider: TracerProvider) -> None:
    token = bind_request_id("evt-1")
    try:
        with trace.get_tracer("test").start_as_current_span("request"):
            carrier = capture_context()
    finally:
        reset_request_id(token)
    stored = {"event_id": "e1", CONTEXT_KEY: carrier}

    published, restored = pop_context(stored)
    assert CONTEXT_KEY not in published
    assert restored["request_id"] == "evt-1" and "traceparent" in restored

    assert get_request_id() is None
    with processing_context(restored) as bound:
        assert bound == get_request_id() == "evt-1"
    assert get_request_id() is None

    _, bad = pop_context({CONTEXT_KEY: {"request_id": "bad id!", "other": "x", "traceparent": 1}})
    with processing_context(bad) as bound:
        assert bound != "bad id!" and len(bound) == 36


def test_12_each_execution_id_is_unique_and_reset() -> None:
    with execution_context("job") as first:
        assert get_request_id() == first
    with execution_context("job") as second:
        assert second != first
    assert get_request_id() is None


# 13: concurrency -------------------------------------------------------------------------


def test_13_no_leak_between_two_concurrent_requests() -> None:
    app = _small_app()

    async def run() -> list[str | None]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as async_client:
            responses = await asyncio.gather(
                async_client.get("/echo", headers={"X-Request-ID": "one"}),
                async_client.get("/echo", headers={"X-Request-ID": "two"}),
            )
        return [response.json()["request_id"] for response in responses]

    assert asyncio.run(run()) == ["one", "two"]
    assert get_request_id() is None


# 14-16: tracing setup, export allow-list, uvicorn access log ------------------------------


def test_14_tracing_off_without_endpoint_endpoint_checked_10_percent_in_production(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = tracing.settings
    monkeypatch.setattr(settings, "otel_exporter_otlp_endpoint", None)
    assert tracing.otlp_endpoint() == ""
    monkeypatch.setattr(settings, "otel_exporter_otlp_endpoint", "https://user:pw@collector:4318")
    with pytest.raises(ValueError):
        tracing.otlp_endpoint()
    monkeypatch.setattr(settings, "otel_exporter_otlp_endpoint", "https://collector:4318")
    assert tracing.otlp_endpoint() == "https://collector:4318/v1/traces"
    fields_set = set(settings.model_fields_set) - {"otel_traces_sampler_arg"}
    monkeypatch.setattr(settings, "__pydantic_fields_set__", fields_set)
    assert tracing.sampling_ratio("production") == 0.1
    assert tracing.sampling_ratio("staging") == 1.0
    monkeypatch.setattr(settings, "otel_traces_sampler_arg", 0.5)
    monkeypatch.setattr(settings, "__pydantic_fields_set__", fields_set | {"otel_traces_sampler_arg"})
    assert tracing.sampling_ratio("production") == 0.5
    # An empty certificate value never turns HTTPS verification off (decision 2026-12-02).
    monkeypatch.setattr(settings, "otel_exporter_otlp_ca_file", "")
    assert tracing.exporter_tls_kwargs()["certificate_file"] is None


def test_15_export_allow_list_removes_url_and_query(
    provider: TracerProvider, exporter: InMemorySpanExporter
) -> None:
    with trace.get_tracer("test").start_as_current_span("GET /x") as span:
        span.set_attribute("url.full", "https://x.example/bot123:secret?token=abc")
        span.set_attribute("http.route", "/x")
    provider.force_flush()
    exported = exporter.get_finished_spans()[-1]
    assert dict(exported.attributes or {}) == {"http.route": "/x"}


def test_16_uvicorn_access_log_off() -> None:
    configure_logging("INFO", {"service.name": "diddigo"})
    assert logging.getLogger("uvicorn.access").disabled
    assert "--no-access-log" in (ROOT / "docker" / "start.sh").read_text(encoding="utf-8")
