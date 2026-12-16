"""OpenTelemetry spans to traces/*.jsonl, and to Langfuse when LANGFUSE_* is set."""

from __future__ import annotations

import base64
import json
import os
import threading
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

from apex.config import get_settings
from apex.redact import redact

MAX_PAYLOAD = 20_000


class JsonlExporter(SpanExporter):
    def __init__(self, folder: Path):
        self.folder = folder
        self._lock = threading.Lock()

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        rows = []
        for s in spans:
            rows.append(
                json.dumps(
                    {
                        "trace_id": f"{s.context.trace_id:032x}",
                        "span_id": f"{s.context.span_id:016x}",
                        "parent_id": f"{s.parent.span_id:016x}" if s.parent else None,
                        "name": s.name,
                        "start": datetime.fromtimestamp(s.start_time / 1e9, UTC).isoformat(),
                        "latency_ms": round((s.end_time - s.start_time) / 1e6, 2),
                        "status": s.status.status_code.name,
                        "attributes": dict(s.attributes or {}),
                    },
                    ensure_ascii=False,
                )
            )
        with self._lock:
            self.folder.mkdir(parents=True, exist_ok=True)
            name = f"{datetime.now(UTC):%Y-%m-%d}.jsonl"
            with open(self.folder / name, "a", encoding="utf-8") as f:
                f.write("\n".join(rows) + "\n")
        return SpanExportResult.SUCCESS


_providers: dict[Path, TracerProvider] = {}


def _tracer() -> trace.Tracer:
    folder = get_settings().traces_dir
    if folder not in _providers:
        provider = TracerProvider(resource=Resource.create({"service.name": "apex"}))
        provider.add_span_processor(SimpleSpanProcessor(JsonlExporter(folder)))
        public, secret = (
            os.environ.get("LANGFUSE_PUBLIC_KEY"),
            os.environ.get("LANGFUSE_SECRET_KEY"),
        )
        if public and secret:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            host = (os.environ.get("LANGFUSE_HOST") or "https://cloud.langfuse.com").rstrip("/")
            token = base64.b64encode(f"{public}:{secret}".encode()).decode()
            exporter = OTLPSpanExporter(
                endpoint=f"{host}/api/public/otel/v1/traces",
                headers={"Authorization": f"Basic {token}"},
            )
            provider.add_span_processor(BatchSpanProcessor(exporter))
        _providers[folder] = provider
    return _providers[folder].get_tracer("apex")


def payload(value: Any) -> str:
    """Redacted JSON for a span attribute. Cut text says so."""
    text = json.dumps(redact(value), ensure_ascii=False, default=str)
    if len(text) > MAX_PAYLOAD:
        text = text[:MAX_PAYLOAD] + f"... [{len(text) - MAX_PAYLOAD} more characters]"
    return text


@contextmanager
def span(name: str, **attributes: Any):
    with _tracer().start_as_current_span(name) as s:
        for key, value in attributes.items():
            if value is not None:
                s.set_attribute(key, value)
        yield s


@contextmanager
def invoice_span(invoice_id: str, trace_id: str | None):
    """Root span of one processing pass. A resumed invoice continues its original trace."""
    context = None
    if trace_id:
        parent = SpanContext(
            int(trace_id, 16), int(trace_id[:16], 16) or 1, True, TraceFlags(TraceFlags.SAMPLED)
        )
        context = trace.set_span_in_context(NonRecordingSpan(parent))
    with _tracer().start_as_current_span("invoice", context=context) as s:
        s.set_attribute("invoice_id", invoice_id)
        yield f"{s.get_span_context().trace_id:032x}"
