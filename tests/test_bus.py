from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.interaction import DurableEventBus


class DurableEventBusTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.bus = DurableEventBus(Path(self.temp.name) / "bus.sqlite3")

    def tearDown(self):
        self.temp.cleanup()

    def test_publish_and_replay(self):
        first = self.bus.publish("turn", {"id": 1})
        second = self.bus.publish("turn", {"id": 2})
        events, cursor = self.bus.read_after(first - 1)
        self.assertEqual([event["payload"]["id"] for event in events], [1, 2])
        self.assertEqual(cursor, second)

    def test_cursors_are_independent(self):
        self.bus.publish("turn", {"id": 1})
        self.bus.publish("turn", {"id": 2})
        after_first, _ = self.bus.read_after(1)
        self.assertEqual([event["payload"]["id"] for event in after_first], [2])

    def test_cursor_reflects_latest(self):
        self.bus.publish("turn", {"id": 1})
        self.assertEqual(self.bus.cursor(), 1)

    def test_topics_are_isolated(self):
        main = self.bus.publish("turn", {"id": 1})
        other = self.bus.publish("note", {"id": 2}, topic="other")
        events, _ = self.bus.read_after(0)
        self.assertEqual([event["seq"] for event in events], [main])
        events, _ = self.bus.read_after(0, topic="other")
        self.assertEqual([event["seq"] for event in events], [other])


if __name__ == "__main__":
    unittest.main()
