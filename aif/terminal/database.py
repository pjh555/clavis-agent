"""Ownership registry for SQLite connections opened by the terminal adapter.

Connections are still owned by the objects that use them; this registry adds a
deterministic inventory, health snapshot and reverse-order close fallback.
"""
from __future__ import annotations

import sqlite3
import threading
from typing import Any, Iterable


def _path_of(connection: Any) -> str:
    try:
        row = connection.execute("PRAGMA database_list").fetchone()
        return str(row[2] or "") if row else ""
    except Exception:
        return ""


class DatabaseRegistry:
    def __init__(self):
        self._lock = threading.RLock()
        self._entries: dict[int, dict[str, Any]] = {}

    def register(self, name: str, connection: Any) -> None:
        if connection is None:
            return
        with self._lock:
            key = id(connection)
            if key in self._entries:
                return
            self._entries[key] = {"name": name, "connection": connection,
                                  "path": _path_of(connection)}

    def register_tree(self, name: str, root: Any, *, depth: int = 4) -> None:
        """Walk a small object graph and register every sqlite3 connection."""
        seen: set[int] = set()

        def visit(obj: Any, level: int) -> None:
            if obj is None or level < 0 or id(obj) in seen:
                return
            seen.add(id(obj))
            connection = getattr(obj, "_conn", None)
            if isinstance(connection, sqlite3.Connection):
                self.register(name, connection)
            for attr in ("vectors", "store", "bus", "wal", "checkpointer",
                         "memory", "runtime", "trajectories", "turn_store"):
                child = getattr(obj, attr, None)
                if child is not None and child is not obj:
                    visit(child, level - 1)

        visit(root, depth)

    def status(self) -> list[dict]:
        with self._lock:
            return [{"name": item["name"], "path": item["path"]}
                    for item in self._entries.values()]

    def close_all(self) -> list[dict]:
        with self._lock:
            entries = list(self._entries.values())
            self._entries.clear()
        results = []
        for item in reversed(entries):
            ok = True
            error = ""
            try:
                item["connection"].close()
            except Exception as exc:
                ok = False
                error = str(exc)
            results.append({"name": item["name"], "path": item["path"],
                            "ok": ok, "error": error})
        return results
