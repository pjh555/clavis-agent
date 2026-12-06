"""Grounding evaluation metrics (element recall / false click rate)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping

from .grounding import CompositeGrounding, GroundingPolicy, GroundedScene


@dataclass(frozen=True)
class GroundingCase:
    id: str
    scene: GroundedScene
    query: str
    expected_id: str


@dataclass(frozen=True)
class GroundingResult:
    id: str
    predicted_id: str
    expected_id: str
    correct: bool
    false_click: bool
    score: float

    def as_dict(self) -> dict:
        return {"id": self.id, "predicted_id": self.predicted_id,
                "expected_id": self.expected_id, "correct": self.correct,
                "false_click": self.false_click, "score": round(self.score, 3)}


def evaluate(cases: Iterable[GroundingCase], *,
             policy: GroundingPolicy | None = None) -> dict:
    results = []
    for case in cases:
        found = CompositeGrounding.locate(case.scene, case.query, policy)
        predicted = found.id if found is not None else ""
        correct = predicted == case.expected_id
        false_click = bool(predicted) and not correct
        results.append(GroundingResult(
            id=case.id, predicted_id=predicted,
            expected_id=case.expected_id, correct=correct,
            false_click=false_click, score=found.confidence if found else 0.0))
    total = len(results)
    correct_count = sum(1 for item in results if item.correct)
    false_clicks = sum(1 for item in results if item.false_click)
    misses = sum(1 for item in results if not item.predicted_id)
    return {
        "total": total,
        "recall": correct_count / total if total else 0.0,
        "false_click_rate": false_clicks / total if total else 0.0,
        "miss_rate": misses / total if total else 0.0,
        "cases": [item.as_dict() for item in results],
    }


def compare(current: Mapping, baseline: Mapping, *,
            max_recall_drop: float = 0.02,
            max_false_click_growth: float = 0.02) -> list[str]:
    errors = []
    if float(current.get("recall") or 0) < float(baseline.get("recall") or 0) - max_recall_drop:
        errors.append("grounding recall regressed")
    if float(current.get("false_click_rate") or 0) > \
            float(baseline.get("false_click_rate") or 0) + max_false_click_growth:
        errors.append("grounding false-click rate regressed")
    return errors
