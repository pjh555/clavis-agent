"""Execution identity and cooperative stop signal for nested adapters."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class ActionContext:
    operation_id: str
    task_id: str
    session_id: str
    cancelled: Callable[[], bool]


current_action: ContextVar[ActionContext | None] = ContextVar("action_context", default=None)


@contextmanager
def action_scope(action: ActionContext):
    token = current_action.set(action)
    try:
        yield
    finally:
        current_action.reset(token)


def action_cancelled() -> bool:
    """Check the current task again between individual OS operations."""
    action = current_action.get()
    return bool(action and action.cancelled())
