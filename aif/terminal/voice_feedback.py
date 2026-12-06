"""Durable playback receipts, including optional human confirmation."""
from __future__ import annotations

import time
from pathlib import Path

from ..sqlite_store import sqlite_connection


class VoiceFeedbackStore:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self._ensure()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS voice_playback (
                    playback_id TEXT PRIMARY KEY,
                    path TEXT NOT NULL,
                    peak INTEGER NOT NULL DEFAULT 0,
                    rms INTEGER NOT NULL DEFAULT 0,
                    audible INTEGER NOT NULL DEFAULT 0,
                    human_audible INTEGER,
                    notes TEXT NOT NULL DEFAULT '',
                    created_ts INTEGER NOT NULL,
                    confirmed_ts INTEGER
                )
            """)

    def record(self, playback_id: str, path: str, metrics: dict) -> None:
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT OR REPLACE INTO voice_playback"
                "(playback_id,path,peak,rms,audible,human_audible,notes,"
                "created_ts,confirmed_ts) VALUES(?,?,?,?,?,NULL,'',?,NULL)",
                (str(playback_id), str(path), int(metrics.get("peak") or 0),
                 int(metrics.get("rms") or 0),
                 1 if metrics.get("audible") else 0, int(time.time())))

    def confirm(self, playback_id: str, audible: bool, notes: str = "") -> dict:
        with sqlite_connection(self.path) as db:
            row = db.execute(
                "SELECT playback_id FROM voice_playback WHERE playback_id=?",
                (str(playback_id),)).fetchone()
            if row is None:
                return {"ok": False, "error": "找不到该播放记录"}
            db.execute(
                "UPDATE voice_playback SET human_audible=?, notes=?, confirmed_ts=? "
                "WHERE playback_id=?",
                (1 if audible else 0, str(notes or "")[:400], int(time.time()),
                 str(playback_id)))
        return {"ok": True, "playback_id": str(playback_id),
                "human_audible": bool(audible)}

    def get(self, playback_id: str) -> dict | None:
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute(
                "SELECT * FROM voice_playback WHERE playback_id=?",
                (str(playback_id),)).fetchone()
        return dict(row) if row is not None else None

    def latest(self, limit: int = 10) -> dict:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT * FROM voice_playback ORDER BY created_ts DESC LIMIT ?",
                (max(1, int(limit)),)).fetchall()
        return {"ok": True, "playbacks": [dict(row) for row in rows]}
