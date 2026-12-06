"""Deterministic tool progress; separate evidence from model prose."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Mapping

from .base import ToolCall

MAX_TASK_PROPOSALS = 512


@dataclass
class ToolProgress:
    calls: dict[str, int] = field(default_factory=dict)
    effects: set[str] = field(default_factory=set)
    blockers: dict[str, tuple[str, str]] = field(default_factory=dict)
    read_errors: dict[str, tuple[str, str]] = field(default_factory=dict)
    succeeded: int = 0
    skipped: int = 0

    def exhausted(self) -> bool:
        return sum(self.calls.values()) >= MAX_TASK_PROPOSALS

    @staticmethod
    def key(call: ToolCall) -> str:
        value = json.dumps([call.name, call.arguments], sort_keys=True,
                           ensure_ascii=False, default=str)
        return hashlib.sha256(value.encode()).hexdigest()

    def reject(self, call: ToolCall, *, side_effect: bool) -> str:
        key = self.key(call)
        attempt = key if side_effect else f"{len(self.effects)}:{key}"
        if side_effect and key in self.effects:
            self.skipped += 1
            return "already_applied"
        if self.calls.get(attempt, 0) >= 2:
            self.skipped += 1
            return "no_progress"
        self.calls[attempt] = self.calls.get(attempt, 0) + 1
        return ""

    def settled(self, call: ToolCall, *, side_effect: bool, ok: bool, error: str) -> None:
        key = self.key(call)
        if ok:
            self.succeeded += 1
            self.blockers.pop(key, None)
            self.read_errors.pop(key, None)
            if side_effect:
                self.effects.add(key)
        else:
            failures = self.blockers if side_effect else self.read_errors
            failures[key] = call.name[:100], (error or "工具未成功")[:240]

    def report(self) -> dict[str, Any]:
        unresolved = (list(self.blockers.values()) if self.blockers
                      else list(self.read_errors.values()) if not self.succeeded else [])
        return {"tool_successes": self.succeeded, "duplicate_calls_skipped": self.skipped,
                "unresolved": [{"tool": name, "error": error}
                               for name, error in unresolved[:8]]}

    def as_dict(self) -> dict[str, Any]:
        return {"calls": dict(self.calls), "effects": sorted(self.effects),
                "blockers": dict(self.blockers), "read_errors": dict(self.read_errors),
                "succeeded": self.succeeded, "skipped": self.skipped}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ToolProgress":
        return cls(calls=dict(value.get("calls") or {}),
                   effects=set(value.get("effects") or []),
                   blockers=dict(value.get("blockers") or {}),
                   read_errors=dict(value.get("read_errors") or {}),
                   succeeded=int(value.get("succeeded") or 0),
                   skipped=int(value.get("skipped") or 0))
