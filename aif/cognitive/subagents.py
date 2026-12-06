"""Isolated child-agent sessions with independent tool allowlists."""
from __future__ import annotations

import inspect
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping


@dataclass(frozen=True)
class SubagentSpec:
    name: str
    system: str = ""
    tools: tuple[str, ...] = ()
    max_steps: int = 24
    max_seconds: float = 180.0
    model: str = ""
    provider: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "SubagentSpec":
        value = value if isinstance(value, Mapping) else {}
        return cls(
            name=str(value.get("name") or "subagent"),
            system=str(value.get("system") or ""),
            tools=tuple(str(item) for item in value.get("tools") or ()
                        if str(item)),
            max_steps=max(1, int(value.get("max_steps") or 24)),
            max_seconds=max(1.0, float(value.get("max_seconds") or 180)),
            model=str(value.get("model") or ""),
            provider=str(value.get("provider") or ""),
            metadata=dict(value.get("metadata") or {}),
        )

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "tools": list(self.tools),
                "max_steps": self.max_steps,
                "max_seconds": self.max_seconds,
                "model": self.model, "provider": self.provider,
                "metadata": dict(self.metadata)}


@dataclass
class SubagentResult:
    name: str
    session_id: str
    ok: bool
    status: str
    reply: str
    latency_ms: int
    tools: tuple[str, ...] = ()
    usage: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    # A child that stopped at a high-risk step carries the proof upward so
    # the caller can escalate it to the parent task instead of losing it.
    approval: dict[str, Any] | None = None
    child_task_id: str = ""

    def as_dict(self) -> dict[str, Any]:
        value = {"name": self.name, "session_id": self.session_id,
                 "ok": self.ok, "status": self.status,
                 "reply": self.reply[:4000], "latency_ms": self.latency_ms,
                 "tools": list(self.tools), "usage": dict(self.usage),
                 "error": self.error}
        if self.approval is not None:
            value["approval"] = dict(self.approval)
            value["child_task_id"] = self.child_task_id
        return value


Runner = Callable[[SubagentSpec, str, str], Mapping[str, Any]]


class SubagentManager:
    """Run child turns without sharing their transcript or tool catalog."""

    def __init__(self, runner: Runner, *, max_workers: int = 4):
        self.runner = runner
        self.max_workers = max(1, int(max_workers))

    def run(self, spec: SubagentSpec, goal: str, *,
            parent_session: str = "",
            cancellation: threading.Event | None = None) -> SubagentResult:
        session_id = ":".join(filter(None, (
            str(parent_session or ""), "sub", spec.name,
            uuid.uuid4().hex[:10])))
        started = time.monotonic()
        if cancellation is not None and cancellation.is_set():
            return SubagentResult(
                spec.name, session_id, False, "cancelled", "",
                0, error="父任务已取消")
        try:
            if "cancellation" in inspect.signature(self.runner).parameters:
                value = self.runner(
                    spec, str(goal or ""), session_id,
                    cancellation=cancellation)
            else:
                value = self.runner(spec, str(goal or ""), session_id)
            value = dict(value or {})
            tools = tuple(dict.fromkeys(
                str(item) for item in value.get("tools") or ()
                if str(item)))
            status = str(value.get("status") or "")
            ok = value.get("ok")
            if ok is None:
                ok = status in ("succeeded", "success", "done", "")
            approval = value.get("approval")
            return SubagentResult(
                spec.name, session_id, bool(ok), status,
                str(value.get("reply") or ""),
                int((time.monotonic() - started) * 1000), tools,
                dict(value.get("usage") or {}), str(value.get("error") or ""),
                dict(approval) if isinstance(approval, Mapping) else None,
                str(value.get("child_task_id") or ""))
        except Exception as error:
            return SubagentResult(
                spec.name, session_id, False, "exception", "",
                int((time.monotonic() - started) * 1000),
                error=str(error)[:500])

    def run_many(self, specs: Iterable[SubagentSpec], goal: str, *,
                 parent_session: str = "",
                 cancellation: threading.Event | None = None) -> list[SubagentResult]:
        items = list(specs)
        if not items:
            return []
        if len(items) == 1:
            return [self.run(items[0], goal, parent_session=parent_session,
                             cancellation=cancellation)]
        results: dict[int, SubagentResult] = {}
        with ThreadPoolExecutor(max_workers=min(self.max_workers,
                                                len(items))) as pool:
            futures = {
                pool.submit(self.run, item, goal,
                            parent_session=parent_session,
                            cancellation=cancellation): index
                for index, item in enumerate(items)}
            for future in as_completed(futures):
                index = futures[future]
                try:
                    results[index] = future.result()
                except Exception as error:
                    spec = items[index]
                    results[index] = SubagentResult(
                        spec.name, "", False, "exception", "", 0,
                        error=str(error)[:500])
        return [results[index] for index in range(len(items))]
