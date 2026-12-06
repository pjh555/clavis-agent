from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from aif.state import FileRetention, Migration, SchemaMigrator, baseline_database


class SchemaMigratorTests(unittest.TestCase):
    def test_migrations_apply_once_in_order(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            calls = []

            def one(db):
                calls.append(1)
                db.execute("CREATE TABLE demo (id INTEGER PRIMARY KEY)")

            def two(db):
                calls.append(2)
                db.execute("INSERT INTO demo DEFAULT VALUES")

            migrator = SchemaMigrator(path, "demo", [
                Migration(2, two), Migration(1, one)])
            first = migrator.ensure()
            second = migrator.ensure()
            self.assertEqual(first["applied"], [1, 2])
            self.assertEqual(second["applied"], [])
            self.assertEqual(calls, [1, 2])
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM demo").fetchone()[0], 1)

    def test_failed_migration_keeps_version(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            def bad(db):
                db.execute("CREATE TABLE partial (id INTEGER)")
                raise RuntimeError("boom")
            migrator = SchemaMigrator(path, "demo", [Migration(1, bad)])
            with self.assertRaises(RuntimeError):
                migrator.ensure()
            self.assertEqual(migrator.current(), 0)


class BaselineTests(unittest.TestCase):
    def test_baseline_records_existing_db(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE keep (id INTEGER)")
                db.execute("INSERT INTO keep VALUES (1)")
            result = baseline_database(path, "aif")
            self.assertEqual(result["applied"], [1])
            self.assertEqual(baseline_database(path, "aif")["applied"], [])
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM keep").fetchone()[0], 1)


class FileRetentionTests(unittest.TestCase):
    def test_plan_and_apply_are_separate(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old = root / "old.txt"
            new = root / "new.txt"
            old.write_text("old", encoding="utf-8")
            new.write_text("new", encoding="utf-8")
            old_time = time.time() - 10 * 86400
            old.touch()
            import os
            os.utime(old, (old_time, old_time))
            retention = FileRetention(root, keep_days=1)
            plan = retention.plan()
            self.assertEqual([item.path.name for item in plan], ["old.txt"])
            self.assertTrue(old.exists())
            result = retention.apply(plan)
            self.assertEqual(result["removed"], 1)
            self.assertFalse(old.exists())
            self.assertTrue(new.exists())


if __name__ == "__main__":
    unittest.main()
