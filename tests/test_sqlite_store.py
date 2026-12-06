from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from aif.sqlite_store import sqlite_connection


class SqliteConnectionTests(unittest.TestCase):
    def test_context_commits_and_closes_connection(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "state.sqlite3"
            with sqlite_connection(path) as connection:
                connection.execute("CREATE TABLE values_table(value TEXT NOT NULL)")
                connection.execute("INSERT INTO values_table(value) VALUES ('saved')")
                owned_connection = connection

            with self.assertRaises(sqlite3.ProgrammingError):
                owned_connection.execute("SELECT 1")
            with sqlite3.connect(path) as reader:
                self.assertEqual(
                    reader.execute("SELECT value FROM values_table").fetchone()[0], "saved"
                )


if __name__ == "__main__":
    unittest.main()
