"""Confidence calibration for grounding sources (a11y/OCR/vision)."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .sqlite_store import sqlite_connection


@dataclass
class SourceStats:
    successes: float = 1.0
    failures: float = 1.0

    @property
    def rate(self) -> float:
        return self.successes / max(1e-9, self.successes + self.failures)


class ConfidenceCalibrator:
    PRIORS = {"uia": 0.88, "a11y": 0.82, "niri": 0.85,
              "vision": 0.58, "ocr": 0.5, "fixture": 0.8, "unknown": 0.4}

    def __init__(self, *, weight: float = 2.0, path: str | Path | None = None):
        self.weight = max(0.1, float(weight))
        self.path = Path(path).expanduser() if path else None
        self._stats: dict[str, SourceStats] = {}
        self._load()

    def _load(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with sqlite_connection(self.path, rows=True) as db:
                db.execute("""
                    CREATE TABLE IF NOT EXISTS confidence_stats (
                        source TEXT PRIMARY KEY,
                        successes REAL NOT NULL DEFAULT 1,
                        failures REAL NOT NULL DEFAULT 1,
                        updated_ts REAL NOT NULL
                    )
                """)
                for row in db.execute("SELECT * FROM confidence_stats").fetchall():
                    self._stats[str(row["source"])] = SourceStats(
                        float(row["successes"] or 1),
                        float(row["failures"] or 1))
        except Exception:
            pass

    def _source(self, source: str) -> SourceStats:
        return self._stats.setdefault(str(source or "unknown"), SourceStats())

    def _persist(self, source: str, stats: SourceStats) -> None:
        if self.path is None:
            return
        try:
            with sqlite_connection(self.path) as db:
                db.execute(
                    "INSERT INTO confidence_stats(source,successes,failures,"
                    "updated_ts) VALUES(?,?,?,?) ON CONFLICT(source) DO UPDATE "
                    "SET successes=excluded.successes, failures=excluded.failures, "
                    "updated_ts=excluded.updated_ts",
                    (str(source), stats.successes, stats.failures, __import__("time").time()))
        except Exception:
            pass

    def calibrate(self, source: str, raw: float) -> float:
        prior = self.PRIORS.get(str(source or "unknown"), 0.4)
        observed = self._source(source).rate
        value = float(raw or 0)
        return max(0.0, min(1.0, (value * self.weight + (prior + observed) / 2)
                             / (self.weight + 1)))

    def observe(self, source: str, *, success: bool) -> None:
        stats = self._source(source)
        if success:
            stats.successes += 1
        else:
            stats.failures += 1
        self._persist(str(source or "unknown"), stats)

    def snapshot(self) -> dict:
        return {source: {"rate": round(stats.rate, 3),
                         "successes": stats.successes,
                         "failures": stats.failures}
                for source, stats in self._stats.items()}
