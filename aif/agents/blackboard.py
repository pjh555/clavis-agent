"""Shared blackboard for per-app agents (UFO Blackboard pattern).

Runners keep their own history, but facts that other specialists need (current
context, observations, trajectories, artifacts) live here so delegation can
actually share state instead of only sharing a plan.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any


SECTIONS = ("context", "observations", "trajectories", "artifacts")


@dataclass(frozen=True)
class BlackboardEntry:
    section: str
    key: str
    value: Any
    source: str = ""
    ts: float = 0.0

    def as_dict(self) -> dict:
        return {"section": self.section, "key": self.key, "value": self.value,
                "source": self.source, "ts": self.ts}


class Blackboard:
    """Thread-safe, bounded sections shared by all runners."""

    def __init__(self, *, limit: int = 24, clock=time.time):
        self.limit = max(1, int(limit))
        self.clock = clock
        self._lock = threading.RLock()
        self._data: dict[str, deque[BlackboardEntry]] = {
            section: deque(maxlen=self.limit) for section in SECTIONS}

    def publish(self, section: str, key: str, value: Any, source: str = "") -> BlackboardEntry:
        if section not in self._data:
            raise ValueError(f"unknown blackboard section: {section}")
        entry = BlackboardEntry(section, str(key or ""), value,
                                str(source or ""), float(self.clock()))
        with self._lock:
            self._data[section].append(entry)
        return entry

    def recall(self, section: str, query: str = "", limit: int = 8) -> list[dict]:
        if section not in self._data:
            return []
        needle = str(query or "").casefold()
        with self._lock:
            entries = list(self._data[section])
        if needle:
            entries = [entry for entry in entries
                       if needle in entry.key.casefold()
                       or needle in str(entry.value).casefold()]
        return [entry.as_dict() for entry in entries[-max(1, int(limit)):]]

    def latest(self, section: str, key: str = "") -> dict | None:
        entries = self.recall(section, key, limit=1)
        return entries[-1] if entries else None

    def snapshot(self) -> dict:
        with self._lock:
            return {section: [entry.as_dict() for entry in list(items)]
                    for section, items in self._data.items()}
