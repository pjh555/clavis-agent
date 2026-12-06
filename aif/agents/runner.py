"""Stateful runner around a per-app agent (UFO-style AppAgent).

The metadata in ``AppAgent`` stays immutable and cheap.  A runner owns the
mutable part: a phased processor, a namespaced history, a blackboard handle
and the tool whitelist.  Runners are cached per agent key, so one specialist
cannot overwrite another specialist's state.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .base import AgentSuggestion, AppAgent
from .blackboard import Blackboard
from .processor import AgentProcessor, ProcessingPhase, ProcessingStrategy


@dataclass
class RunnerSnapshot:
    key: str
    namespace: str
    state: str
    tools: list[str]
    history: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"key": self.key, "namespace": self.namespace,
                "state": self.state, "tools": list(self.tools),
                "history": [dict(item) for item in self.history]}


class AppAgentRunner:
    """Advance one specialist through observe -> plan -> act -> verify."""

    def __init__(self, agent: AppAgent, *, limit: int = 24):
        self.agent = agent
        self.namespace = f"agent.{agent.key}"
        self.state = "idle"
        self.history: list[dict] = []
        self.limit = max(1, int(limit))
        self.blackboard: Blackboard | None = None
        self.processor = AgentProcessor(self._strategies())

    def _strategies(self) -> dict[ProcessingPhase, list[ProcessingStrategy]]:
        return {
            ProcessingPhase.OBSERVE: [ProcessingStrategy(
                "observe", self._observe, provides=("observation",))],
            ProcessingPhase.PLAN: [ProcessingStrategy(
                "suggest", self._suggest, requires=("observation",),
                provides=("suggestion",))],
            ProcessingPhase.ACT: [ProcessingStrategy(
                "record", self._record, requires=("suggestion",),
                provides=("recorded",))],
            ProcessingPhase.VERIFY: [ProcessingStrategy(
                "accept", self._accept, requires=("recorded",),
                provides=("verified",))],
        }

    def bind_blackboard(self, blackboard: Blackboard) -> None:
        self.blackboard = blackboard

    def _observe(self, state: dict[str, Any]) -> dict[str, Any]:
        self.state = "observing"
        perception = state.get("perception") or {}
        if self.blackboard is not None:
            self.blackboard.publish("observations", self.agent.key,
                                    perception, source="runner")
        return {"observation": bool(perception)}

    def _suggest(self, state: dict[str, Any]) -> dict[str, Any]:
        self.state = "planning"
        suggestion = self.agent.suggest(
            state.get("identity") or {}, state.get("perception") or {},
            state.get("situation") or {})
        return {"suggestion": suggestion}

    def _record(self, state: dict[str, Any]) -> dict[str, Any]:
        self.state = "acting"
        suggestion = state.get("suggestion")
        if isinstance(suggestion, AgentSuggestion):
            self.history.append({"namespace": self.namespace,
                                 **suggestion.as_dict()})
            self.history = self.history[-self.limit:]
            if self.blackboard is not None:
                self.blackboard.publish("context", self.agent.key,
                                        suggestion.as_dict(), source="runner")
        return {"recorded": True}

    def _accept(self, state: dict[str, Any]) -> dict[str, Any]:
        self.state = "verifying"
        return {"verified": True}

    def step(self, identity: Any, perception: dict | None = None,
             situation: dict | None = None) -> AgentSuggestion | None:
        """Run one bounded cycle; never raises for a bad observation."""
        identity_value = identity.as_dict() if hasattr(identity, "as_dict") else identity
        state: dict[str, Any] = {
            "identity": identity_value, "perception": perception or {},
            "situation": situation or {},
        }
        result = self.processor.run(state)
        self.state = "idle"
        if result.status != "done":
            return None
        suggestion = state.get("suggestion")
        return suggestion if isinstance(suggestion, AgentSuggestion) else None

    def snapshot(self) -> dict:
        return RunnerSnapshot(self.agent.key, self.namespace, self.state,
                              list(self.agent.tools), self.history).as_dict()
