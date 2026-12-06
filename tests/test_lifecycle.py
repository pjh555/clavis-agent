from __future__ import annotations

import unittest

from aif.terminal.lifecycle import Lifecycle


class LifecycleTests(unittest.TestCase):
    def test_reverse_order(self):
        events = []
        lifecycle = Lifecycle()
        lifecycle.add("aif", lambda: events.append("aif"))
        lifecycle.add("producer", lambda: events.append("producer"))
        lifecycle.add("http", lambda: events.append("http"))
        lifecycle.close()
        self.assertEqual(events, ["http", "producer", "aif"])

    def test_close_is_idempotent(self):
        events = []
        lifecycle = Lifecycle()
        lifecycle.add("resource", lambda: events.append("resource"))
        first = lifecycle.close()
        second = lifecycle.close()
        self.assertEqual(events, ["resource"])
        self.assertEqual(first, second)

    def test_failure_does_not_stop_shutdown(self):
        events = []
        lifecycle = Lifecycle()
        lifecycle.add("first", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        lifecycle.add("second", lambda: events.append("second"))
        results = lifecycle.close()
        self.assertEqual(events, ["second"])
        self.assertEqual([item["ok"] for item in results], [True, False])


if __name__ == "__main__":
    unittest.main()
