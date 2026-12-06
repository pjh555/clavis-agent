"""Phased processing with strategy dependency validation (UFO processor style)."""
from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ProcessingPhase(str, Enum):
    OBSERVE = "observe"
    PLAN = "plan"
    ACT = "act"
    VERIFY = "verify"


PHASE_ORDER = (ProcessingPhase.OBSERVE, ProcessingPhase.PLAN,
               ProcessingPhase.ACT, ProcessingPhase.VERIFY)


@dataclass(frozen=True)
class ProcessingStrategy:
    name: str
    run: Callable[[dict[str, Any]], dict[str, Any]]
    requires: tuple[str, ...] = ()
    provides: tuple[str, ...] = ()


@dataclass
class ProcessingResult:
    status: str  # done | waiting | error
    state: dict[str, Any] = field(default_factory=dict)
    trace: list[dict] = field(default_factory=list)
    error: str = ""

    def as_dict(self) -> dict:
        return {"status": self.status, "error": self.error,
                "trace": list(self.trace)}


class AgentProcessor:
    """Run strategies phase by phase; refuse to run with missing dependencies."""

    def __init__(self, strategies: Mapping[ProcessingPhase, Sequence[ProcessingStrategy]],
                 *, clock=time.time):
        self.strategies = {phase: list(items) for phase, items in strategies.items()}
        self.clock = clock
        self.trace: list[dict] = []

    def validate(self, state: Mapping[str, Any]) -> list[str]:
        """Return dependency errors without running any strategy."""
        available = set(state)
        errors: list[str] = []
        for phase in PHASE_ORDER:
            for strategy in self.strategies.get(phase, ()):  # noqa: E501
                missing = [key for key in strategy.requires if key not in available]
                if missing:
                    errors.append(f"{phase.value}:{strategy.name} 缺少依赖：{','.join(missing)}")
                available.update(strategy.provides)
        return errors

    def run(self, state: dict[str, Any]) -> ProcessingResult:
        self.trace = []
        errors = self.validate(state)
        if errors:
            return ProcessingResult("error", state, self.trace, "; ".join(errors))
        for phase in PHASE_ORDER:
            for strategy in self.strategies.get(phase, ()):
                try:
                    data = strategy.run(state) or {}
                except Exception as error:
                    return ProcessingResult("error", state, self.trace,
                                            f"{phase.value}:{strategy.name}: {error}")
                if not isinstance(data, dict):
                    return ProcessingResult("error", state, self.trace,
                                            f"{phase.value}:{strategy.name} 返回非字典")
                state.update(data)
                self.trace.append({"phase": phase.value, "strategy": strategy.name,
                                   "at": float(self.clock()), "keys": sorted(data)})
                if data.get("status") == "waiting":
                    return ProcessingResult("waiting", state, self.trace)
        return ProcessingResult("done", state, self.trace)
