"""Optional OTLP export of finished spans — off unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set.

`configure_otlp_export(endpoint)` does nothing and imports nothing from the
OpenTelemetry SDK when the endpoint is empty, so tracing stays log-only. With an
endpoint, every span finished by `tracing.start_span` is converted to an SDK
`ReadableSpan` (same trace and span ids) and queued on a `BatchSpanProcessor` that
sends it with the OTLP HTTP exporter to `<endpoint>/v1/traces`. Any OTLP HTTP
receiver works: Langfuse, Arize Phoenix, Grafana Tempo, or a local collector.

Spans were sanitized when their attributes were set; nothing here adds content.
"""

from __future__ import annotations

import atexit
import hashlib
import logging
import re
from typing import Any
from urllib.parse import unquote

from app.core.observability.sanitize import sanitize_span_attributes
from app.core.observability.tracing import Span, set_span_export_hook

logger = logging.getLogger(__name__)

DEFAULT_SERVICE_NAME = "learnlens-api"
_HEX = re.compile(r"^[0-9a-f]+$")

_processor: Any = None
_configured_for: tuple[str, str, str] | None = None


def otlp_traces_url(endpoint: str) -> str:
    """The OTLP HTTP traces URL for a base endpoint (as the SDK builds it from the env var)."""
    base = endpoint.strip().rstrip("/")
    return base if base.endswith("/v1/traces") else f"{base}/v1/traces"


def parse_otlp_headers(raw: str) -> dict[str, str]:
    """`key=value,key2=value2` (the `OTEL_EXPORTER_OTLP_HEADERS` format), URL-decoded."""
    headers: dict[str, str] = {}
    for part in (raw or "").split(","):
        key, sep, value = part.partition("=")
        if sep and key.strip():
            headers[unquote(key.strip())] = unquote(value.strip())
    return headers


def otlp_export_enabled() -> bool:
    return _processor is not None


def configure_otlp_export(
    endpoint: str | None,
    *,
    headers: str = "",
    service_name: str = DEFAULT_SERVICE_NAME,
    session: Any = None,
) -> Any | None:
    """Export finished spans over OTLP HTTP; returns the batch processor, or None when off.

    Idempotent for the same settings. `session` (a `requests.Session`) is for tests.
    """
    global _processor, _configured_for
    target = (endpoint or "").strip()
    key = (target, headers or "", service_name)
    if _processor is not None and _configured_for == key and session is None:
        return _processor
    shutdown_otlp_export()
    if not target:
        return None

    # Imported only when export is on: with the variable unset the SDK never loads.
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    exporter = OTLPSpanExporter(
        endpoint=otlp_traces_url(target),
        headers=parse_otlp_headers(headers) or None,
        session=session,
    )
    processor = BatchSpanProcessor(exporter)
    resource = Resource.create({"service.name": service_name or DEFAULT_SERVICE_NAME})

    def _export(span: Span) -> None:
        processor.on_end(_readable_span(span, resource))

    set_span_export_hook(_export)
    _processor = processor
    _configured_for = key
    logger.info("otlp_export_enabled", extra={"otlp_endpoint": otlp_traces_url(target)})
    return processor


def shutdown_otlp_export() -> None:
    """Stop exporting: flush what is queued and remove the hook. Safe to call when off."""
    global _processor, _configured_for
    processor = _processor
    _processor = None
    _configured_for = None
    set_span_export_hook(None)
    if processor is not None:
        try:
            processor.shutdown()
        except Exception:  # noqa: BLE001 — shutdown must not fail the caller
            logger.debug("otlp_export_shutdown_failed", exc_info=True)


atexit.register(shutdown_otlp_export)


def _otel_id(value: str | None, hex_len: int) -> int:
    """Our ids as OTel ints. A non-hex id (a caller-supplied trace id) is hashed, stably."""
    raw = (value or "").strip().lower()
    if len(raw) == hex_len and _HEX.match(raw) and int(raw, 16) != 0:
        return int(raw, 16)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:hex_len]
    return int(digest, 16) or 1


def _otel_attributes(attributes: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    """OTel accepts primitives and lists of one primitive type: flatten dicts, drop None."""
    out: dict[str, Any] = {}
    for key, value in attributes.items():
        name = f"{prefix}{key}"
        if value is None:
            continue
        if isinstance(value, (bool, int, float, str)):
            out[name] = value
        elif isinstance(value, dict):
            out.update(_otel_attributes(value, prefix=f"{name}."))
        elif isinstance(value, (list, tuple)):
            items = [item for item in value if isinstance(item, (bool, int, float, str))]
            if items and len({type(item) for item in items}) == 1:
                out[name] = items
    return out


def _readable_span(span: Span, resource: Any) -> Any:
    from opentelemetry.sdk.trace import ReadableSpan
    from opentelemetry.trace import SpanContext, SpanKind, Status, StatusCode, TraceFlags

    trace_id = _otel_id(span.context.trace_id, 32)
    context = SpanContext(
        trace_id=trace_id,
        span_id=_otel_id(span.context.span_id, 16),
        is_remote=False,
        trace_flags=TraceFlags(TraceFlags.SAMPLED),
    )
    parent = None
    if span.context.parent_span_id:
        parent = SpanContext(
            trace_id=trace_id,
            span_id=_otel_id(span.context.parent_span_id, 16),
            is_remote=True,
            trace_flags=TraceFlags(TraceFlags.SAMPLED),
        )
    attributes = _otel_attributes(span.attributes)
    # The request id may come from a client header: it goes through the sanitizer too.
    attributes.update(sanitize_span_attributes({"learnlens.request_id": span.context.request_id}))
    # The error code travels as the status description (attributes stay as sanitized).
    status = (
        Status(StatusCode.ERROR, span.error_code or "error")
        if span.status == "error"
        else Status(StatusCode.OK)
    )
    return ReadableSpan(
        name=span.name,
        context=context,
        parent=parent,
        resource=resource,
        attributes=attributes,
        kind=SpanKind.CLIENT if span.name.startswith("gen_ai.") else SpanKind.INTERNAL,
        status=status,
        start_time=span.started_ns,
        end_time=span.ended_ns or span.started_ns,
    )
