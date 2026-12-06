from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from aif.terminal.database import DatabaseRegistry


class DatabaseRegistryTests(unittest.TestCase):
    def test_register_tree_and_close(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            connection = sqlite3.connect(str(path))
            nested = type("Nested", (), {"_conn": connection})()
            root = type("Root", (), {"store": nested})()
            registry = DatabaseRegistry()
            registry.register_tree("aif", root)
            status = registry.status()
            self.assertEqual(len(status), 1)
            self.assertEqual(status[0]["path"], str(path))
            results = registry.close_all()
            self.assertTrue(results[0]["ok"])
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")
            self.assertEqual(registry.status(), [])

    def test_close_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temp:
            connection = sqlite3.connect(str(Path(temp) / "x.sqlite3"))
            registry = DatabaseRegistry()
            registry.register("x", connection)
            first = registry.close_all()
            second = registry.close_all()
            self.assertEqual(len(first), 1)
            self.assertEqual(second, [])


if __name__ == "__main__":
    unittest.main()
