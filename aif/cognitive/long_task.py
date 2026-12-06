"""Long-task planning, budgets and resumable cognitive checkpoints.

The cognitive engine used to stop after a fixed number of model steps and lose
the in-flight tool history.  This module adds:

* a small, explicit task checklist for multi-clause goals;
* a bounded long-task budget (steps / tool calls / wall clock);
* a serializable checkpoint that preserves the wire history and progress so a
  paused task can continue in a later turn.

It deliberately contains no model or tool calls; the engine owns those.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Mapping

_CLAUSE_SPLIT = re.compile(
    r"(?:然后|接着|之后|再|并且|同时|;|；|。|\n)+", re.I)
MAX_PLAN_ITEMS = 8
MAX_CHECKPOINT_MESSAGES = 80
MAX_CHECKPOINT_CHARS = 120_000


@dataclass
class PlanItem:
    id: str
    goal: str
    status: str = "pending"  # pending | doing | done | failed
    evidence: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "goal": self.goal, "status": self.status,
                "evidence": self.evidence}


@dataclass
class TaskChecklist:
    goal: str
    items: list[PlanItem] = field(default_factory=list)

    @classmethod
    def from_goal(cls, goal: str, *, max_items: int = MAX_PLAN_ITEMS) -> "TaskChecklist":
        text = str(goal or "").strip()
        clauses = [part.strip(" ，,、") for part in _CLAUSE_SPLIT.split(text)]
        clauses = [part for part in clauses if part]
        if len(clauses) <= 1:
            clauses = [text or "完成用户目标"]
        return cls(
            goal=text,
            items=[PlanItem(f"p{index + 1}", clause)
                   for index, clause in enumerate(clauses[:max_items])],
        )

    @classmethod
    def from_dict(cls, value: Mapping[str, Any] | None) -> "TaskChecklist":
        value = value if isinstance(value, Mapping) else {}
        items = []
        for index, raw in enumerate(value.get("items") or []):
            if not isinstance(raw, Mapping):
                continue
            items.append(PlanItem(
                id=str(raw.get("id") or f"p{index + 1}"),
                goal=str(raw.get("goal") or ""),
                status=str(raw.get("status") or "pending"),
                evidence=str(raw.get("evidence") or ""),
            ))
        return cls(goal=str(value.get("goal") or ""), items=items)

    def as_dict(self) -> dict[str, Any]:
        return {"goal": self.goal,
                "items": [item.as_dict() for item in self.items]}

    def render(self) -> str:
        if len(self.items) <= 1:
            return ""
        lines = ["任务计划（按顺序推进；完成一项再进入下一项）："]
        for item in self.items:
            lines.append(f"- [{item.status}] {item.goal}")
        return "\n".join(lines)

    def mark(self, item_id: str, status: str, evidence: str = "") -> None:
        for item in self.items:
            if item.id == item_id:
                item.status = status
                if evidence:
                    item.evidence = evidence
                return


@dataclass(frozen=True)
class LongTaskBudget:
    max_steps: int = 32
    max_tool_calls: int = 128
    max_seconds: float = 300.0

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> "LongTaskBudget":
        config = config if isinstance(config, Mapping) else {}
        aif = config.get("aif") if isinstance(config.get("aif"), Mapping) else {}
        long = aif.get("long_task") if isinstance(aif.get("long_task"), Mapping) else {}
        enabled = long.get("enabled", True) is not False
        if not enabled:
            steps = max(1, int(aif.get("max_steps") or 12))
            return cls(steps, max(steps * 4, 16), 120.0)
        steps = max(1, int(long.get("max_steps") or aif.get("max_steps") or 32))
        tool_calls = max(steps, int(long.get("max_tool_calls") or steps * 4))
        seconds = max(10.0, float(long.get("max_seconds") or 300))
        return cls(steps, tool_calls, seconds)


@dataclass
class TaskCheckpoint:
    wire: list[dict[str, Any]] = field(default_factory=list)
    plan: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, Any] = field(default_factory=dict)
    iterations: int = 0
    tool_calls: int = 0
    trace: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    citations: list[dict[str, Any]] = field(default_factory=list)
    recent_calls: list[str] = field(default_factory=list)
    started_at: float = 0.0
    reason: str = ""
    tool_progress: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "wire": trim_wire(self.wire),
            "plan": dict(self.plan),
            "usage": dict(self.usage),
            "iterations": int(self.iterations),
            "tool_calls": int(self.tool_calls),
            "trace": list(self.trace[-80:]),
            "artifacts": list(self.artifacts[-40:]),
            "citations": list(self.citations[-40:]),
            "recent_calls": list(self.recent_calls[-12:]),
            "started_at": float(self.started_at or time.time()),
            "reason": self.reason,
            "tool_progress": dict(self.tool_progress),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any] | None) -> "TaskCheckpoint":
        value = value if isinstance(value, Mapping) else {}
        return cls(
            wire=[dict(item) for item in value.get("wire") or []
                  if isinstance(item, Mapping)],
            plan=dict(value.get("plan") or {}),
            usage=dict(value.get("usage") or {}),
            iterations=int(value.get("iterations") or 0),
            tool_calls=int(value.get("tool_calls") or 0),
            trace=[dict(item) for item in value.get("trace") or []
                   if isinstance(item, Mapping)],
            artifacts=[dict(item) for item in value.get("artifacts") or []
                       if isinstance(item, Mapping)],
            citations=[dict(item) for item in value.get("citations") or []
                       if isinstance(item, Mapping)],
            recent_calls=[str(item) for item in value.get("recent_calls") or []],
            started_at=float(value.get("started_at") or 0.0),
            reason=str(value.get("reason") or ""),
            tool_progress=dict(value.get("tool_progress") or {}),
        )


class WireLimitError(ValueError):
    """The required goal and current tool exchange cannot fit safely."""


def tool_call_ids(message: Mapping[str, Any]) -> tuple[str, ...]:
    if message.get("role") != "assistant":
        return ()
    for field, id_key, entry_type in (
            ("tool_calls", "id", None), ("_output_items", "call_id", "function_call"),
            ("_messages_content", "id", "tool_use")):
        ids = tuple(str(item.get(id_key) or "")
                    for item in message.get(field) or []
                    if isinstance(item, Mapping) and
                    (entry_type is None or item.get("type") == entry_type))
        if ids:
            return ids
    return ()


def trim_wire(messages: list[dict[str, Any]], *,
              max_messages: int = MAX_CHECKPOINT_MESSAGES,
              max_chars: int = MAX_CHECKPOINT_CHARS,
              allow_pending: bool = True) -> list[dict[str, Any]]:
    """Keep the active user goal and whole assistant/tool exchanges."""
    items = [dict(item) for item in messages if isinstance(item, Mapping)]
    groups: list[list[dict[str, Any]]] = []
    index = 0
    while index < len(items):
        message = items[index]
        index += 1
        if message.get("role") == "tool":
            continue
        ids = set(tool_call_ids(message))
        batch = [message]
        if ids:
            while index < len(items) and items[index].get("role") == "tool":
                result = items[index]
                index += 1
                call_id = str(result.get("tool_call_id") or "")
                if call_id in ids:
                    ids.remove(call_id)
                    batch.append(result)
            if ids:
                if index != len(items):
                    continue  # Incomplete historical exchange from an older turn.
                if not allow_pending:
                    raise WireLimitError("latest tool exchange is incomplete")
        groups.append(batch)
    if not groups:
        return []
    pinned = [position for position, group in enumerate(groups)
              if group[0].get("_aif_goal") is True and group[0].get("role") == "user"]
    last = len(groups) - 1
    goal = pinned[-1] if pinned else None
    protected = {last}
    if goal is not None:
        protected.add(goal)
        latest_tools = next((position for position in range(last, goal, -1)
                             if tool_call_ids(groups[position][0])), None)
        if latest_tools is not None:
            protected.add(latest_tools)
    chosen = list(enumerate(groups))

    def flatten() -> list[dict[str, Any]]:
        return [item for _, group in chosen for item in group]

    fitted = flatten()
    while len(fitted) > max_messages or wire_chars(fitted) > max_chars:
        removable = next((i for i, (position, _) in enumerate(chosen)
                          if position not in protected), None)
        if removable is None:
            break
        chosen.pop(removable)
        fitted = flatten()
    if len(fitted) > max_messages:
        raise WireLimitError("required tool exchange exceeds the message budget")
    if wire_chars(fitted) <= max_chars:
        return fitted

    original = fitted
    for limit in (4096, 1024, 256, 0):
        fitted = [_compact_receipt(item, limit) for item in original]
        if wire_chars(fitted) <= max_chars:
            return fitted
    raise WireLimitError("current goal and tool exchange exceed the context budget")


def _compact_receipt(message: dict[str, Any], limit: int) -> dict[str, Any]:
    content = message.get("content")
    if message.get("role") != "tool" or not isinstance(content, str) or len(content) <= limit:
        return message
    payload = {"context_truncated": True, "preview": content[:limit]}
    # Keep success/failure machine-readable without keeping the entire result.
    match = re.match(r'\s*\{\s*"ok"\s*:\s*(true|false)', content)
    if match:
        payload["ok"] = match[1] == "true"
    return {**message, "content": json.dumps(payload, ensure_ascii=False)}


def _budget_value(value: Any, field: str = "") -> Any:
    # Inline image bytes are not proportional to the provider's vision tokens.
    # Charge a conservative fixed estimate without altering the wire payload.
    if isinstance(value, str) and (
            value.startswith("data:image/") or (field == "data" and len(value) > 8192)):
        return " " * 4096
    if isinstance(value, Mapping):
        return {key: _budget_value(item, str(key)) for key, item in value.items()}
    if isinstance(value, list):
        return [_budget_value(item) for item in value]
    return value


def wire_chars(messages: list[dict[str, Any]]) -> int:
    return sum(len(json.dumps(_budget_value(message), ensure_ascii=False, default=str))
               for message in messages)
