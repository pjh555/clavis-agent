from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from aif.migrations import run_state_migrations


class MigrationTests(unittest.TestCase):
    def test_legacy_operations_gets_trace_column_and_trace_table(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "aif.sqlite3"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE capability_operations ("
                           "operation_id TEXT PRIMARY KEY, task_id TEXT, session_id TEXT,"
                           "capability TEXT, arguments_hash TEXT, arguments TEXT,"
                           "status TEXT, attempts INTEGER, output TEXT, error TEXT,"
                           "created_ts INTEGER, started_ts INTEGER, finished_ts INTEGER)")
            results = run_state_migrations(root)
            self.assertTrue(results)
            with sqlite3.connect(path) as db:
                columns = {row[1] for row in db.execute("PRAGMA table_info(capability_operations)")}
                self.assertIn("trace_id", columns)
                tables = {row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertIn("trace_events", tables)
                self.assertIn("schema_version", tables)
            # idempotent
            self.assertTrue(all(not item["applied"] for item in run_state_migrations(root)))


if __name__ == "__main__":
    unittest.main()


class ActivityKnowledgeMigrationTests(unittest.TestCase):
    def test_activity_and_knowledge_tables_are_created(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "activity.sqlite3").touch()
            (root / "knowledge.sqlite3").touch()
            results = run_state_migrations(root)
            self.assertTrue(any(item["component"] == "activity" for item in results))
            with sqlite3.connect(root / "activity.sqlite3") as db:
                tables = {row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertIn("activity", tables)
                columns = {row[1] for row in db.execute("PRAGMA table_info(activity)")}
                self.assertIn("media_album", columns)
            with sqlite3.connect(root / "knowledge.sqlite3") as db:
                tables = {row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertIn("facts", tables)
                self.assertIn("recommendation_log", tables)
                columns = {row[1] for row in db.execute("PRAGMA table_info(facts)")}
                self.assertIn("tags", columns)
