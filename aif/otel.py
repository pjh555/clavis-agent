"""Lightweight OTel-compatible span and metric events.

The full OTel SDK is intentionally not a runtime dependency.  Spans and
metrics are written into the existing event stream so they can be exported by
a collector without adding another storage system.
"""
from __future__ import annotations

import time
from contextlib import contextmanager
from typing import Any, Iterator


class Telemetry:
    def __init__(self, sink: Any | None = None, *, enabled: bool = True):
        self.sink = sink
        self.enabled = enabled

    def _emit(self, kind: str, payload: dict[str, Any]) -> None:
        if not self.enabled or self.sink is None:
            return
        append = getattr(self.sink, "append_agent_event", None)
        if not callable(append):
            return
        try:
            append(kind, payload=payload)
        except Exception:
            # Telemetry is best-effort; it must never fail a plan.
            return

    @contextmanager
    def span(self, name: str, **attrs: Any) -> Iterator[dict[str, Any]]:
        span = {"name": name, "trace_id": str(attrs.get("trace_id") or ""),
                "start": time.time(), "attributes": dict(attrs), "status": "ok"}
        self._emit("otel.span.start", span)
        try:
            yield span
        except Exception as error:
            span["status"] = "error"
            span["error"] = str(error)[:500]
            self._emit("otel.span.end", span)
            raise
        else:
            span["end"] = time.time()
            span["duration_ms"] = int(
                max(0.0, span["end"] - span["start"]) * 1000)
            self._emit("otel.span.end", span)

    def metric(self, name: str, value: float, **labels: Any) -> None:
        self._emit("otel.metric", {"name": name, "value": float(value),
                                   "labels": dict(labels), "ts": time.time()})
