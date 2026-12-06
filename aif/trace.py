"""Request/turn/task trace correlation.

One context variable is enough for the local daemon: every inbound turn, task
resume or interaction event opens a scope, and capability audit/journal/log
records read the current id without threading it through every call signature.
"""
from __future__ import annotations

import contextvars
import uuid
from contextlib import contextmanager
from typing import Iterator


_CURRENT: contextvars.ContextVar[str] = contextvars.ContextVar(
    "clavis_trace_id", default="")


def new_trace_id() -> str:
    return "trace_" + uuid.uuid4().hex


def current_trace() -> str:
    return _CURRENT.get()


@contextmanager
def trace_scope(trace_id: str = "") -> Iterator[str]:
    """Open a trace scope; nested scopes keep the existing id by default."""
    value = trace_id or current_trace() or new_trace_id()
    token = _CURRENT.set(value)
    try:
        yield value
    finally:
        _CURRENT.reset(token)
