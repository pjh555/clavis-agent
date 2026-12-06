"""Single-use approvals for a specific persisted task step."""
from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any

from .operations import OperationJournal
from .protocol import ActionStep, Task, new_id


TargetProvider = Callable[[str, Mapping[str, Any]], Mapping[str, Any] | None]


class TaskApprovals:
    def __init__(self, target: TargetProvider | None = None, *,
                 clock: Callable[[], float] = time.time, ttl: int = 300,
                 device: Callable[[], str] | None = None):
        self.target = target or (lambda _tool, _arguments: {})
        self.clock = clock
        self.ttl = ttl
        self.device = device

    def _binding(self, task: Task, step: ActionStep, arguments: dict) -> dict | None:
        if self.device is not None and task.device_id != self.device():
            return None
        target = self.target(step.capability, arguments)
        if target is None:
            return None
        return {"task_id": task.task_id, "step_id": step.step_id,
                "session_id": task.session_id, "device_id": task.device_id,
                "capability": step.capability,
                "arguments_hash": OperationJournal.arguments_hash(arguments),
                "target": dict(target)}

    def issue(self, task: Task, step: ActionStep, arguments: dict) -> dict | None:
        binding = self._binding(task, step, arguments)
        if binding is None:
            return None
        now = self.clock()
        return {"id": new_id("approval"), "issued_at": now, "expires_at": now + self.ttl,
                "binding": binding}

    def verify(self, approval: Mapping, task: Task, step: ActionStep,
               arguments: dict) -> bool:
        issued, expires = approval.get("issued_at"), approval.get("expires_at")
        return (isinstance(issued, (float, int)) and isinstance(expires, (float, int))
                and issued <= self.clock() < expires
                and approval.get("binding") == self._binding(task, step, arguments))
