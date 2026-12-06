"""Per-tool permission modes and first-use grants."""
from __future__ import annotations

import time
from pathlib import Path

from .sqlite_store import sqlite_connection

ALWAYS_ALLOW = "always_allow"
ASK_FIRST_TIME = "ask_first_time"
ASK_EVERY_TIME = "ask_every_time"
MODES = (ALWAYS_ALLOW, ASK_FIRST_TIME, ASK_EVERY_TIME)


def default_mode(risk: str) -> str:
    risk = str(risk or "low").lower()
    if risk == "high":
        return ASK_EVERY_TIME
    # Keep the legacy Clavis behavior for low/medium risk.  Explicit modes
    # (ask_first_time / ask_every_time) are opt-in per tool.
    return ALWAYS_ALLOW


class ToolPermissionStore:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self._ensure()

    def _ensure(self) -> None:
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS tool_permissions (
                    tool TEXT PRIMARY KEY,
                    mode TEXT NOT NULL,
                    updated_ts REAL NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS tool_permission_grants (
                    tool TEXT PRIMARY KEY,
                    granted_ts REAL NOT NULL
                )
            """)

    def mode_for(self, tool: str, risk: str = "low") -> str:
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute(
                "SELECT mode FROM tool_permissions WHERE tool=?",
                (str(tool),)).fetchone()
        if row is not None and str(row["mode"]) in MODES:
            return str(row["mode"])
        return default_mode(risk)

    def set_mode(self, tool: str, mode: str) -> str:
        mode = str(mode or "").lower()
        if mode not in MODES:
            raise ValueError(f"unknown permission mode: {mode}")
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT INTO tool_permissions(tool,mode,updated_ts) VALUES(?,?,?) "
                "ON CONFLICT(tool) DO UPDATE SET mode=excluded.mode,"
                "updated_ts=excluded.updated_ts",
                (str(tool), mode, time.time()))
        return mode

    def grant(self, tool: str) -> None:
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT INTO tool_permission_grants(tool,granted_ts) VALUES(?,?) "
                "ON CONFLICT(tool) DO UPDATE SET granted_ts=excluded.granted_ts",
                (str(tool), time.time()))

    def is_granted(self, tool: str) -> bool:
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute(
                "SELECT 1 FROM tool_permission_grants WHERE tool=?",
                (str(tool),)).fetchone()
        return row is not None

    def revoke(self, tool: str) -> bool:
        with sqlite_connection(self.path) as db:
            cursor = db.execute(
                "DELETE FROM tool_permission_grants WHERE tool=?", (str(tool),))
        return cursor.rowcount == 1

    def snapshot(self, limit: int = 200) -> list[dict]:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT p.tool,p.mode,p.updated_ts,"
                "CASE WHEN g.tool IS NULL THEN 0 ELSE 1 END AS granted "
                "FROM tool_permissions p LEFT JOIN tool_permission_grants g "
                "ON g.tool=p.tool ORDER BY p.updated_ts DESC LIMIT ?",
                (max(1, min(1000, int(limit))),)).fetchall()
        return [dict(row) for row in rows]
