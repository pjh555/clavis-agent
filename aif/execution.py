"""One command/event/task execution boundary for every terminal adapter."""
from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping


class ExecutionError(RuntimeError):
    pass


class ExecutionCancelled(ExecutionError):
    pass


@dataclass(frozen=True)
class ExecutionRequest:
    kind: str  # command | event | task
    name: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)


@dataclass(frozen=True)
class ExecutionOutcome:
    """Dispatch receipt; the domain result in value owns the task status."""
    request_id: str
    kind: str
    name: str
    status: str  # done | failed | cancelled
    value: Any = None
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "done"

    def unwrap(self) -> Any:
        if self.status == "cancelled":
            raise ExecutionCancelled(self.error or "execution cancelled")
        if self.status != "done":
            raise ExecutionError(self.error or "execution failed")
        return self.value


class ExecutionCore:
    """Typed dispatcher shared by HTTP, Unix, AIP and proactive adapters.

    Domain runtimes remain specialized ports, but transports no longer choose
    and invoke them independently. This boundary owns operation naming and
    dispatch outcomes, not approval, task status, or action recovery.
    """

    KINDS = frozenset(("command", "event", "task"))

    def __init__(self):
        self._handlers: dict[tuple[str, str], Callable[[Mapping[str, Any]], Any]] = {}
        self._lock = threading.RLock()

    def register(self, kind: str, name: str,
                 handler: Callable[[Mapping[str, Any]], Any]) -> None:
        key = (str(kind), str(name))
        if key[0] not in self.KINDS:
            raise ValueError(f"unknown execution kind: {key[0]}")
        with self._lock:
            if key in self._handlers:
                raise ValueError(f"execution handler already registered: {key}")
            self._handlers[key] = handler

    def execute(self, request: ExecutionRequest) -> ExecutionOutcome:
        key = (request.kind, request.name)
        with self._lock:
            handler = self._handlers.get(key)
        if handler is None:
            return ExecutionOutcome(
                request.request_id, request.kind, request.name, "failed",
                error=f"unknown execution operation: {request.kind}/{request.name}")
        try:
            value = handler(request.payload)
        except ExecutionCancelled as error:
            return ExecutionOutcome(
                request.request_id, request.kind, request.name, "cancelled",
                error=str(error))
        except Exception as error:
            return ExecutionOutcome(
                request.request_id, request.kind, request.name, "failed",
                error=str(error))
        return ExecutionOutcome(
            request.request_id, request.kind, request.name, "done", value=value)

    def run(self, kind: str, name: str,
            payload: Mapping[str, Any] | None = None) -> Any:
        return self.execute(ExecutionRequest(kind, name, payload or {})).unwrap()

    def operations(self) -> list[str]:
        with self._lock:
            return [f"{kind}/{name}" for kind, name in sorted(self._handlers)]
