"""App-agent contract: one specialist per app category instead of one prompt."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class AgentSuggestion:
    strategy: str
    message: str
    goal: str
    confidence: float
    rationale: str = ""

    def as_dict(self) -> dict:
        return {"strategy": self.strategy, "message": self.message,
                "goal": self.goal, "confidence": self.confidence,
                "rationale": self.rationale}


@dataclass
class AppAgent:
    key: str
    category: str
    verbs: tuple[str, ...]
    tone: str
    tools: tuple[str, ...] = ()
    strategy: str = "generic"

    def suggest(self, identity, perception: dict, situation: dict) -> AgentSuggestion | None:
        functions = [str(item) for item in (perception.get("functions") or [])[:3]]
        if not functions:
            return None
        name = (identity.get("name", "") if isinstance(identity, dict)
                else getattr(identity, "name", "")) or "当前应用"
        return AgentSuggestion(
            strategy=self.strategy,
            message=f"{functions[0]}，我直接来。",
            goal=f"对{name}：{functions[0]}",
            confidence=0.75,
            rationale=f"{self.key} 应用代理基于观测给出建议")
