"""OpenTelemetry tracing.

Span hierarchy per case invocation:

    case.run | case.resume                       (root; attrs: case.id, provider)
      node.<name>                                (agent / graph node; attrs: route, step)
        llm.<task>                               (gen_ai.* attrs: model, tokens, cost, latency)
        tool.<name>                              (tool.name, permission decision, retries)
        guardrail.<name>                         (decision, score)

Attribute names follow the OpenTelemetry GenAI semantic conventions where they exist
(`gen_ai.system`, `gen_ai.request.model`, `gen_ai.usage.input_tokens`, ...), so the same
spans render in Arize Phoenix or Langfuse when exported over OTLP.

Exporters:
  jsonl   (default) -> data/traces.jsonl, PII-redacted, also feeds the web UI
  console           -> stdout
  otlp              -> AGENTOPS_OTLP_ENDPOINT (requires the `otlp` extra)
"""

from __future__ import annotations

import json
import threading
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.trace import Tracer

from agentops.governance.redaction import redact_obj


def span_to_dict(span: ReadableSpan) -> dict[str, Any]:
    ctx = span.get_span_context()
    start, end = span.start_time or 0, span.end_time or 0
    return {
        "name": span.name,
        "trace_id": format(ctx.trace_id, "032x"),
        "span_id": format(ctx.span_id, "016x"),
        "parent_id": format(span.parent.span_id, "016x") if span.parent else None,
        "start": datetime.fromtimestamp(start / 1e9, UTC).isoformat(),
        "start_ns": start,
        "duration_ms": round((end - start) / 1e6, 3),
        "status": span.status.status_code.name,
        "attributes": redact_obj(dict(span.attributes or {})),
        "events": [
            {"name": e.name, "attributes": redact_obj(dict(e.attributes or {}))}
            for e in span.events
        ],
    }


class JsonlSpanExporter(SpanExporter):
    """Append redacted spans to a JSONL file (local, dependency-free trace store)."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        with self._lock, self.path.open("a") as fh:
            for s in spans:
                fh.write(json.dumps(span_to_dict(s), default=str) + "\n")
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:  # pragma: no cover - nothing to release
        pass


def build_tracer(
    exporter: str, data_dir: Path, service_name: str, otlp_endpoint: str | None = None
) -> tuple[Tracer, TracerProvider]:
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    if exporter in ("jsonl", "console", "otlp"):
        # The local JSONL store is always on (unless "none") so the UI and metrics work.
        provider.add_span_processor(
            SimpleSpanProcessor(JsonlSpanExporter(data_dir / "traces.jsonl"))
        )
    if exporter == "console":
        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
    if exporter == "otlp":
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        except ImportError as exc:  # pragma: no cover - optional extra
            raise RuntimeError("OTLP export needs: uv sync --extra otlp") from exc
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=otlp_endpoint)))
    return provider.get_tracer("agentops"), provider


def read_spans(path: Path, case_id: str | None = None) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out = []
    with path.open() as fh:
        for line in fh:
            if not line.strip():
                continue
            rec = json.loads(line)
            if case_id is None or rec.get("attributes", {}).get("case.id") == case_id:
                out.append(rec)
    out.sort(key=lambda r: r.get("start_ns", 0))
    return out
