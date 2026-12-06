"""Deterministic cognitive benchmark: intent, decision, clarification, lessons."""
from __future__ import annotations

import json
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..intent import IntentClassifier, build_context
from .core import CognitiveCore


@dataclass(frozen=True)
class CognitiveCase:
    id: str
    text: str
    expected_action: str = ""
    expected_intent: str = ""
    active_app: str = ""
    session_id: str = "cognitive-bench"

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "CognitiveCase":
        value = value if isinstance(value, Mapping) else {}
        return cls(str(value.get("id") or "case"), str(value.get("text") or ""),
                   str(value.get("expected_action") or ""),
                   str(value.get("expected_intent") or ""),
                   str(value.get("active_app") or ""),
                   str(value.get("session_id") or "cognitive-bench"))


@dataclass(frozen=True)
class CognitiveResult:
    id: str
    intent: str
    action: str
    expected_action: str
    expected_intent: str
    action_ok: bool
    intent_ok: bool
    clarification: bool
    reply: str = ""

    @property
    def ok(self) -> bool:
        return self.action_ok and self.intent_ok

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "intent": self.intent, "action": self.action,
                "expected_action": self.expected_action,
                "expected_intent": self.expected_intent,
                "action_ok": self.action_ok, "intent_ok": self.intent_ok,
                "clarification": self.clarification, "reply": self.reply}


def run_case(core: CognitiveCore, case: CognitiveCase) -> CognitiveResult:
    classifier = IntentClassifier()
    intent = classifier.classify(case.text)
    context = build_context(case.session_id, "bench",
                            active_app=case.active_app)
    goal = core.begin_turn(case.session_id, case.text)
    decision = core.decide(text=case.text, intent=intent,
                           context=context, goal=goal)
    action_ok = (not case.expected_action
                 or decision.action == case.expected_action)
    intent_ok = (not case.expected_intent
                 or intent.kind.value == case.expected_intent)
    core.finish(session_id=case.session_id, goal=goal,
                status="succeeded" if decision.action in ("act", "respond")
                else "blocked", reply=decision.clarification or decision.reason)
    return CognitiveResult(case.id, intent.kind.value, decision.action,
                           case.expected_action, case.expected_intent,
                           action_ok, intent_ok,
                           decision.action == "ask",
                           decision.clarification or decision.reason)


def run_suite(cases: Iterable[CognitiveCase], *, path: str | Path) -> list[CognitiveResult]:
    core = CognitiveCore(path)
    return [run_case(core, case) for case in cases]


def summarize(results: Iterable[CognitiveResult]) -> dict[str, Any]:
    items = list(results)
    if not items:
        return {"total": 0, "accuracy": 0.0, "intent_accuracy": 0.0,
                "action_accuracy": 0.0, "clarification_rate": 0.0}
    return {
        "total": len(items),
        "accuracy": sum(1 for item in items if item.ok) / len(items),
        "intent_accuracy": sum(1 for item in items if item.intent_ok) / len(items),
        "action_accuracy": sum(1 for item in items if item.action_ok) / len(items),
        "clarification_rate": sum(1 for item in items if item.clarification) / len(items),
        "failures": [item.as_dict() for item in items if not item.ok],
    }


def compare(current: Mapping[str, Any], baseline: Mapping[str, Any], *,
            max_drop: float = 0.02) -> list[str]:
    errors = []
    for key in ("accuracy", "intent_accuracy", "action_accuracy"):
        if float(current.get(key) or 0) < float(baseline.get(key) or 0) - max_drop:
            errors.append(f"{key} regressed")
    return errors


def load_cases(path: str | Path) -> list[CognitiveCase]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    items = data.get("cases") if isinstance(data, dict) else data
    return [CognitiveCase.from_dict(item) for item in items or []
            if isinstance(item, Mapping)]
