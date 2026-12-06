from __future__ import annotations

import unittest

from aif.otel import Telemetry


class _Sink:
    def __init__(self):
        self.events = []

    def append_agent_event(self, kind, *, payload=None, **kwargs):
        self.events.append((kind, dict(payload or {})))


class TelemetryTests(unittest.TestCase):
    def test_span_and_metric_events(self):
        sink = _Sink()
        telemetry = Telemetry(sink)
        with telemetry.span("plan.run", plan_id="p1"):
            telemetry.metric("tokens", 42.0, plan_id="p1")
        kinds = [kind for kind, _ in sink.events]
        self.assertEqual(kinds, ["otel.span.start", "otel.metric",
                                "otel.span.end"])
        span = sink.events[-1][1]
        self.assertEqual(span["status"], "ok")
        self.assertIn("duration_ms", span)
        self.assertEqual(sink.events[1][1]["value"], 42.0)

    def test_span_error_is_recorded(self):
        sink = _Sink()
        telemetry = Telemetry(sink)
        with self.assertRaises(RuntimeError):
            with telemetry.span("plan.run"):
                raise RuntimeError("boom")
        self.assertEqual(sink.events[-1][1]["status"], "error")
        self.assertIn("boom", sink.events[-1][1]["error"])


if __name__ == "__main__":
    unittest.main()
