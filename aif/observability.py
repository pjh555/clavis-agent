"""Runtime observability: counters, latency samples and turn replay."""
from __future__ import annotations

import json
import threading
import time
import uuid
from collections import defaultdict, deque
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .sqlite_store import sqlite_connection
from .redact import redact_value


class PersistenceStats:
    """Count swallowed persistence failures instead of hiding them."""

    def __init__(self):
        self._lock = threading.Lock()
        self.errors = 0
        self.last_where = ""
        self.last_error = ""

    def record(self, where: str, error: Any) -> None:
        with self._lock:
            self.errors += 1
            self.last_where = str(where)
            self.last_error = str(error)[:300]

    def snapshot(self) -> dict:
        with self._lock:
            return {"errors": self.errors, "last_where": self.last_where,
                    "last_error": self.last_error}


PERSISTENCE = PersistenceStats()


class Metrics:
    def __init__(self, window: int = 500):
        self._lock = threading.RLock()
        self.counters: dict[str, int] = defaultdict(int)
        self.latencies: dict[str, deque] = defaultdict(lambda: deque(maxlen=window))
        self.errors: deque = deque(maxlen=50)

    def observe(self, name: str, latency_ms: int = 0, *, error: str = "") -> None:
        with self._lock:
            self.counters[name] += 1
            if latency_ms:
                self.latencies[name].append(latency_ms)
            if error:
                self.errors.append({"name": name, "error": error,
                                    "ts": int(time.time())})

    def snapshot(self) -> dict:
        with self._lock:
            summary = {}
            for name, values in self.latencies.items():
                ordered = sorted(values)
                summary[name] = {
                    "count": self.counters.get(name, 0),
                    "avg_ms": round(sum(values) / len(values), 2) if values else 0,
                    "p95_ms": ordered[int(len(ordered) * 0.95)] if ordered else 0,
                }
            for name, count in self.counters.items():
                if name not in summary:
                    summary[name] = {"count": count, "avg_ms": 0, "p95_ms": 0}
            return {"ok": True, "metrics": summary,
                    "errors": list(self.errors)[-10:]}


class TraceStore:
    """Persisted trace spans for turn -> llm -> tool -> approval causality."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self._ensure()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS trace_events (
                    trace_id TEXT NOT NULL,
                    span_id TEXT NOT NULL,
                    parent_id TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL,
                    name TEXT NOT NULL,
                    start_ts REAL NOT NULL,
                    end_ts REAL NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'running',
                    attrs TEXT NOT NULL DEFAULT '{}'
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS idx_trace_events_trace "
                       "ON trace_events(trace_id, start_ts)")

    @contextmanager
    def span(self, trace_id: str, kind: str, name: str, *,
             parent_id: str = "", attrs: dict[str, Any] | None = None):
        span_id = "span_" + uuid.uuid4().hex
        started = time.time()
        status = "ok"
        try:
            yield span_id
        except Exception as error:
            status = "error"
            attrs = {**(attrs or {}), "error": str(error)[:300]}
            raise
        finally:
            self.record(trace_id, span_id, kind=kind, name=name,
                        parent_id=parent_id, start_ts=started,
                        end_ts=time.time(), status=status, attrs=attrs or {})

    def prune(self, *, max_age_days: float = 7,
              max_count: int = 100000) -> dict[str, int]:
        deleted = 0
        cutoff = time.time() - max(0.0, float(max_age_days)) * 86400
        with sqlite_connection(self.path) as db:
            if max_age_days > 0:
                cursor = db.execute(
                    "DELETE FROM trace_events WHERE start_ts < ?", (cutoff,))
                deleted += int(cursor.rowcount or 0)
            if max_count > 0:
                cursor = db.execute(
                    "DELETE FROM trace_events WHERE span_id IN ("
                    "SELECT span_id FROM trace_events ORDER BY start_ts DESC "
                    "LIMIT -1 OFFSET ?)", (int(max_count),))
                deleted += int(cursor.rowcount or 0)
        return {"deleted": deleted}

    def record(self, trace_id: str, span_id: str, *, kind: str, name: str,
               parent_id: str = "", start_ts: float = 0.0, end_ts: float = 0.0,
               status: str = "ok", attrs: dict[str, Any] | None = None) -> None:
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT OR REPLACE INTO trace_events"
                "(trace_id,span_id,parent_id,kind,name,start_ts,end_ts,status,attrs) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (str(trace_id), str(span_id), str(parent_id), str(kind), str(name),
                 float(start_ts or time.time()), float(end_ts or time.time()),
                 str(status), json.dumps(redact_value(attrs or {}),
                                        ensure_ascii=False, default=str)))

    def tree(self, trace_id: str) -> list[dict]:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT * FROM trace_events WHERE trace_id=? ORDER BY start_ts",
                (str(trace_id),)).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            try:
                item["attrs"] = json.loads(item.get("attrs") or "{}")
            except ValueError:
                item["attrs"] = {}
            out.append(item)
        return out
