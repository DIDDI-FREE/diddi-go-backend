"""P6: OTLP tracing. Off when no endpoint. Standard `OTEL_*` names only.

Copied from the reference skeleton (`coord/standards/reference/service-skeleton`). DiddiGo
difference: the env vars are read through `settings` (same `OTEL_*` names, already set in the
Portainer stack): `OTEL_EXPORTER_OTLP_ENDPOINT` (empty = off), `OTEL_EXPORTER_OTLP_HEADERS`,
`OTEL_TRACES_SAMPLER_ARG`, the CA / client certificate files. An empty certificate value is
ignored, so the exporter always verifies HTTPS with the normal CA list (decision 2026-12-02).
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, SpanLimits, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from app_base.core.settings import settings

PROPAGATOR = TraceContextTextMapPropagator()  # W3C only, no baggage.
ALLOWED_SPAN_ATTRIBUTES = frozenset(
    {
        "http.request.method",
        "http.response.status_code",
        "http.route",
        "messaging.attempt",
        "job.type",
    }
)
_provider: TracerProvider | None = None


def extract(carrier: dict[str, str]) -> Context:
    """Read a W3C traceparent into an empty context. Bad values are ignored, never invented."""
    return PROPAGATOR.extract(carrier=carrier, context=Context())


def current_trace_fields() -> dict[str, str]:
    span_context = trace.get_current_span().get_span_context()
    if not span_context.is_valid:
        return {}
    return {
        "trace_id": format(span_context.trace_id, "032x"),
        "span_id": format(span_context.span_id, "016x"),
    }


def otlp_endpoint() -> str:
    generic = (settings.otel_exporter_otlp_endpoint or "").strip()
    if not generic:
        return ""
    endpoint = generic.rstrip("/")
    if not endpoint.endswith("/v1/traces"):
        endpoint += "/v1/traces"
    parsed = urlparse(endpoint)
    if not parsed.hostname or parsed.username or parsed.password or parsed.query:
        raise ValueError("OTLP endpoint must have a host and no credentials or query")
    return endpoint


def sampling_ratio(environment: str) -> float:
    """ParentBased 10 % in production, 100 % elsewhere; `OTEL_TRACES_SAMPLER_ARG` overrides."""
    if "otel_traces_sampler_arg" in settings.model_fields_set:
        try:
            return min(max(float(settings.otel_traces_sampler_arg), 0.0), 1.0)
        except (TypeError, ValueError):
            pass
    return 0.1 if environment.lower() in {"production", "prod"} else 1.0


def otlp_headers() -> dict[str, str]:
    value = settings.otel_exporter_otlp_headers or ""
    return {
        item.split("=", 1)[0].strip(): item.split("=", 1)[1].strip()
        for item in value.split(",")
        if "=" in item
    }


def optional_file(value: str | None) -> str | None:
    """An empty value means "not set" (never "do not verify")."""
    return (value or "").strip() or None


def exporter_tls_kwargs() -> dict[str, str | None]:
    return {
        "certificate_file": optional_file(settings.otel_exporter_otlp_ca_file),
        "client_certificate_file": optional_file(settings.otel_exporter_otlp_client_certificate_file),
        "client_key_file": optional_file(settings.otel_exporter_otlp_client_key_file),
    }


class SafeBatchProcessor(BatchSpanProcessor):
    """Export only allow-listed attributes: no URL, query, header, SQL or exception text."""

    def on_end(self, span: ReadableSpan) -> None:
        if not span.context.trace_flags.sampled:
            return
        attributes = {
            key: value
            for key, value in (span.attributes or {}).items()
            if key in ALLOWED_SPAN_ATTRIBUTES
        }
        safe = ReadableSpan(
            name=span.name[:160],
            context=span.context,
            parent=span.parent,
            resource=span.resource,
            attributes=attributes,
            events=(),
            links=span.links,
            kind=span.kind,
            status=trace.Status(span.status.status_code),
            start_time=span.start_time,
            end_time=span.end_time,
            instrumentation_scope=span.instrumentation_scope,
        )
        super().on_end(safe)


def configure_tracing(
    resource: dict[str, Any], environment: str, *, exporter: SpanExporter | None = None
) -> TracerProvider | None:
    """Start tracing when an endpoint (or a test exporter) is given. Idempotent.

    Collector configuration never prevents the API from starting.
    """
    global _provider
    if _provider is not None:
        return _provider
    try:
        endpoint = "" if exporter is not None else otlp_endpoint()
    except ValueError:
        return None
    if exporter is None and not endpoint:
        return None
    provider = TracerProvider(
        shutdown_on_exit=False,
        resource=Resource.create(resource),
        span_limits=SpanLimits(max_attributes=32, max_events=0, max_links=8),
        sampler=ParentBased(TraceIdRatioBased(sampling_ratio(environment))),
    )
    provider.add_span_processor(
        SafeBatchProcessor(
            exporter
            or OTLPSpanExporter(
                endpoint=endpoint,
                headers=otlp_headers(),
                timeout=settings.otel_export_timeout_seconds,
                **exporter_tls_kwargs(),
            ),
            max_queue_size=settings.otel_max_queue_size,
            schedule_delay_millis=settings.otel_schedule_delay_ms,
            export_timeout_millis=int(settings.otel_export_timeout_seconds * 1000),
        )
    )
    trace.set_tracer_provider(provider)
    try:
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

        HTTPXClientInstrumentor().instrument(tracer_provider=provider)
    except Exception:  # traceparent on outgoing calls is a plus; tracing still works without
        pass
    _provider = provider
    return provider


def shutdown_tracing() -> None:
    global _provider
    if _provider is not None:
        _provider.force_flush(timeout_millis=4500)
        _provider.shutdown()
        _provider = None
