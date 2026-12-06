"""Typed boundary contracts for the agent runtime.

The repository still has legacy dict payloads at HTTP edges.  New code should
construct these values instead of passing unvalidated maps through the core.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from .errors import ErrorKind


@dataclass(frozen=True)
class ToolResult:
    ok: bool
    output: Any = None
    error: str = ""
    kind: ErrorKind = ErrorKind.NONE
    trace_id: str = ""

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ToolResult":
        ok = bool(value.get("ok", "error" not in value))
        try:
            kind = ErrorKind(str(value.get("kind") or ("none" if ok else "tool_error")))
        except ValueError:
            kind = ErrorKind.UNKNOWN
        return cls(ok=ok, output=value.get("output"), error=str(value.get("error") or ""),
                   kind=kind, trace_id=str(value.get("trace_id") or ""))

    def as_dict(self) -> dict:
        return {"ok": self.ok, "output": self.output, "error": self.error,
                "kind": self.kind.value, "trace_id": self.trace_id}


@dataclass(frozen=True)
class ApprovalView:
    id: str
    task_id: str
    session_id: str = ""
    goal: str = ""
    capability: str = ""
    risk: str = "medium"
    target: Mapping[str, Any] = field(default_factory=dict)
    arguments_preview: str = ""
    issued_at: float = 0.0
    expires_at: float = 0.0
    trace_id: str = ""

    @classmethod
    def from_task(cls, task: Mapping[str, Any], step: Mapping[str, Any],
                  proof: Mapping[str, Any]) -> "ApprovalView":
        binding = proof.get("binding") if isinstance(proof.get("binding"), Mapping) else {}
        return cls(
            id=str(proof.get("id") or ""),
            task_id=str(task.get("task_id") or ""),
            session_id=str(task.get("session_id") or ""),
            goal=str(task.get("goal") or ""),
            capability=str(step.get("capability") or binding.get("capability") or ""),
            risk=str(step.get("risk") or "medium"),
            target=dict(binding.get("target") or {}),
            arguments_preview=str(step.get("arguments_preview") or ""),
            issued_at=float(proof.get("issued_at") or 0),
            expires_at=float(proof.get("expires_at") or 0),
            trace_id=str((task.get("meta") or {}).get("trace_id") or ""),
        )

    def as_dict(self) -> dict:
        return {"id": self.id, "task_id": self.task_id,
                "session_id": self.session_id, "goal": self.goal,
                "capability": self.capability, "risk": self.risk,
                "target": dict(self.target),
                "arguments_preview": self.arguments_preview,
                "issued_at": self.issued_at, "expires_at": self.expires_at,
                "trace_id": self.trace_id}
