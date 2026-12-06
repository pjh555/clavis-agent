"""Structured runtime log with levels, categories and correlation ids."""
from __future__ import annotations

import json
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from ..trace import current_trace
from ..redact import redact_text, redact_value


@dataclass
class LogRecord:
    ts: float
    level: str
    category: str
    message: str
    request_id: str = ""
    task_id: str = ""
    trace_id: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"ts": self.ts, "level": self.level, "category": self.category,
                "message": self.message, "request_id": self.request_id,
                "task_id": self.task_id, "trace_id": self.trace_id,
                "details": self.details}


class EventLogger:
    def __init__(self, capacity: int = 300):
        self._records: deque[LogRecord] = deque(maxlen=capacity)
        self._lock = threading.RLock()

    def emit(self, level: str, category: str, message: str, *,
             request_id: str = "", task_id: str = "", **details: Any) -> LogRecord:
        record = LogRecord(time.time(), str(level).upper(), category,
                           redact_text(message),
                           request_id, task_id, current_trace(),
                           redact_value(details))
        with self._lock:
            self._records.append(record)
        sys.stderr.write(json.dumps(record.as_dict(), ensure_ascii=False) + "\n")
        return record

    def records(self, *, level: str = "", category: str = "", limit: int = 50) -> list[dict]:
        with self._lock:
            items = list(self._records)
        if level:
            items = [item for item in items if item.level == level.upper()]
        if category:
            items = [item for item in items if item.category == category]
        return [item.as_dict() for item in items[-limit:]]
