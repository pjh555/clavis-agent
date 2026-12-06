from __future__ import annotations

import unittest

from aif.terminal.structured_log import EventLogger


class StructuredLogTests(unittest.TestCase):
    def test_records_level_and_correlation(self):
        logger = EventLogger()
        logger.emit("warning", "capability", "denied", request_id="r1", tool="run_shell")
        records = logger.records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["level"], "WARNING")
        self.assertEqual(records[0]["request_id"], "r1")
        self.assertEqual(records[0]["details"]["tool"], "run_shell")

    def test_filter_by_level_and_category(self):
        logger = EventLogger()
        logger.emit("info", "http", "one")
        logger.emit("error", "http", "two")
        logger.emit("error", "task", "three")
        records = logger.records(level="error", category="http")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["message"], "two")

    def test_capacity_is_bounded(self):
        logger = EventLogger(capacity=3)
        for index in range(5):
            logger.emit("info", "http", str(index))
        self.assertEqual(len(logger.records()), 3)


if __name__ == "__main__":
    unittest.main()
