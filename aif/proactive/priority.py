"""Interruption-cost policy for proactive suggestions."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class InterruptionContext:
    app: str = ""
    category: str = ""
    activity: str = ""
    in_meeting: bool = False
    in_game: bool = False
    in_video: bool = False
    last_interrupt_ts: float = 0.0
    acceptance_rate: float = 0.5
    now: float = field(default_factory=time.time)


@dataclass(frozen=True)
class InterruptionDecision:
    allow: bool
    score: float
    benefit: float
    cost: float
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {"allow": self.allow, "score": round(self.score, 3),
                "benefit": round(self.benefit, 3), "cost": round(self.cost, 3),
                "reason": self.reason}


class InterruptionPolicy:
    def __init__(self, *, threshold: float = 0.12, cooldown_seconds: float = 120):
        self.threshold = float(threshold)
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))

    def assess(self, *, urgency: float, confidence: float,
               context: InterruptionContext) -> InterruptionDecision:
        benefit = 0.65 * max(0.0, min(1.0, urgency)) + 0.35 * max(
            0.0, min(1.0, confidence))
        cost = 0.15
        if context.in_meeting:
            cost += 0.45
        if context.in_game:
            cost += 0.30
        if context.in_video:
            cost += 0.25
        if context.last_interrupt_ts and (
                context.now - context.last_interrupt_ts < self.cooldown_seconds):
            cost += 0.25
        cost += 0.20 * (1.0 - max(0.0, min(1.0, context.acceptance_rate)))
        score = benefit - cost
        allow = score >= self.threshold
        reason = ("收益高于打断成本" if allow else
                  "当前场景打断成本过高或收益不足")
        return InterruptionDecision(allow, score, benefit, cost, reason)
