"""Run each turn through the same AIF command, approvals, and journal as HTTP."""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Callable

from ..protocol import Modality, TerminalKind


@dataclass(frozen=True)
class Turn:
    id: str
    session: str
    text: str
    voice: bool
    cancelled: threading.Event = field(default_factory=threading.Event)


class AgentBrain:
    def __init__(self, chat: Callable, config: Callable[[], dict]):
        self.chat, self.config = chat, config

    def __call__(self, turn: Turn, stream: Callable[[dict], None],
                 context: Callable[[], dict]) -> dict:
        cfg = self.config()
        if cfg.get("enabled") is False or (cfg.get("realtime") or {}).get("enabled") is not True:
            raise RuntimeError("Realtime disabled")
        if turn.cancelled.is_set():
            return {}
        options = {"stream": True, "stream_callback": stream, "cancellation": turn.cancelled,
                   "realtime_context": context, "realtime": True}
        result = self.chat(cfg, turn.text, turn.session,
                           options=options, terminal=TerminalKind.DESKTOP,
                           modality=Modality.VOICE if turn.voice else Modality.KEYBOARD)
        task = (result.get("aip") or {}).get("task") or {}
        # Never stream raw tool values, model reasoning, internal plans or credentials.
        return {"text": str(result.get("reply") or ""), "status": result.get("task_status") or "",
                "task_id": str(task.get("task_id") or "")}


class Sentences:
    """Read out complete clauses as they arrive, without waiting for the final reply."""
    def __init__(self):
        self.pending = ""
        self.received = ""

    def feed(self, delta: str) -> list[str]:
        self.received += delta
        clauses = []
        for char in delta:
            self.pending += char
            if (char in "。！？!?\n" or self.pending.endswith(". ") or len(self.pending) >= 100
                    or (len(self.pending) >= 36 and char in "，,、 ")):
                if self.pending.strip():
                    clauses.append(self.pending.strip())
                self.pending = ""
        return clauses

    def finish(self, reply: str) -> list[str]:
        # A non-streaming model may only return the assembled result.
        tail = reply[len(self.received):] if reply.startswith(self.received) else ""
        parts = self.feed(tail)
        if self.pending.strip():
            parts.append(self.pending.strip())
        self.pending = ""
        return parts
