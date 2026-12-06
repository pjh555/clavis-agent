"""Utility-based choice between act, respond, explore and ask."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..protocol import Intent, IntentKind
from .deep_utility import DeepUtilityBandit, features as deep_features

_ACTIONABLE = {
    IntentKind.OPEN_APP, IntentKind.APP_TASK, IntentKind.OPEN_URL,
    IntentKind.SEARCH_WEB, IntentKind.READ_URL, IntentKind.CREATE_DOCUMENT,
    IntentKind.CONTROL_WINDOW, IntentKind.INPUT_TEXT, IntentKind.CLIPBOARD,
    IntentKind.AUDIO_CONTROL, IntentKind.ANDROID_ACTION, IntentKind.TRANSLATE,
    IntentKind.TRANSFER, IntentKind.CONFIRM, IntentKind.CANCEL,
    IntentKind.SYSTEM_STATUS,
}


@dataclass(frozen=True)
class UtilityOption:
    action: str
    utility: float
    components: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"action": self.action, "utility": round(self.utility, 3),
                "components": {key: round(value, 3)
                               for key, value in self.components.items()}}


@dataclass(frozen=True)
class UtilityDecision:
    action: str
    utility: float
    reason: str
    options: tuple[UtilityOption, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {"action": self.action, "utility": round(self.utility, 3),
                "reason": self.reason,
                "options": [item.as_dict() for item in self.options]}


class UtilityPolicy:
    def __init__(self, *, ask_threshold: float = 0.45,
                 exploration_threshold: float = 0.4, learner: Any = None,
                 deep: DeepUtilityBandit | None = None, rl: Any = None):
        self.ask_threshold = float(ask_threshold)
        self.exploration_threshold = float(exploration_threshold)
        self.learner = learner
        self.deep = deep
        self.rl = rl

    def choose(self, *, text: str, intent: Intent, goal: Any,
               ambiguity: float = 0.0, has_tools: bool = True,
               risk_tolerance: float = 0.5) -> UtilityDecision:
        confidence = max(0.0, min(1.0, float(intent.confidence)))
        actionable = intent.kind in _ACTIONABLE
        chat = intent.kind is IntentKind.CHAT
        target = bool(str(getattr(intent, "utterance", "") or "").strip())
        risk = 0.25 if actionable else 0.05
        act = (0.75 * confidence + 0.15 * (1.0 if target else 0.0)
               + 0.10 * (1.0 if actionable else 0.0)
               - risk * (1.0 - risk_tolerance))
        ask = (0.55 * ambiguity + 0.35 * (1.0 - confidence)
               + 0.10 * (0.0 if actionable else 1.0)
               - 0.10 * risk_tolerance)
        respond = 0.85 if chat else 0.25
        explore = (0.45 if (has_tools and confidence < self.exploration_threshold)
                   else 0.0)
        raw = (UtilityOption("act", act,
                             {"confidence": confidence, "risk": risk}),
               UtilityOption("ask", ask, {"ambiguity": ambiguity}),
               UtilityOption("respond", respond, {"chat": float(chat)}),
               UtilityOption("explore", explore, {"has_tools": float(has_tools)}))
        context_key = _context_key(intent, ambiguity, risk_tolerance)
        deep_scores = {}
        if self.deep is not None:
            try:
                deep_scores = self.deep.scores(deep_features(
                    confidence=confidence, ambiguity=ambiguity, risk=risk,
                    actionable=actionable, chat=chat, has_tools=has_tools,
                    risk_tolerance=risk_tolerance))
            except Exception:
                deep_scores = {}
        rl_scores = {}
        if self.rl is not None:
            try:
                rl_scores = self.rl.q_values(deep_features(
                    confidence=confidence, ambiguity=ambiguity, risk=risk,
                    actionable=actionable, chat=chat, has_tools=has_tools,
                    risk_tolerance=risk_tolerance))
            except Exception:
                rl_scores = {}
        options = []
        for item in raw:
            adjusted = item.utility
            if item.action in deep_scores:
                adjusted += 0.5 * (deep_scores[item.action] - 0.25)
            if item.action in rl_scores:
                import math
                adjusted += 0.25 * math.tanh(rl_scores[item.action])
            if self.learner is not None:
                try:
                    adjusted += self.learner.adjust(
                        item.action, item.components, context=context_key)
                    adjusted += self.learner.ucb(item.action, context_key)
                except Exception:
                    pass
            options.append(UtilityOption(item.action, adjusted,
                                         {**item.components,
                                          "prior": item.utility}))
        options = tuple(options)
        # Ask is the safe fallback when ambiguity dominates, but a confident
        # actionable intent should still act.
        scores = {item.action: item.utility for item in options}
        if ambiguity >= 0.55 and scores["ask"] >= scores["act"] - 0.1:
            action = "ask"
        elif chat and scores["respond"] >= scores["ask"]:
            action = "respond"
        elif actionable and scores["act"] >= max(scores["ask"], scores["respond"]):
            action = "act"
        elif scores["explore"] > max(scores["ask"], scores["act"], scores["respond"]):
            action = "explore"
        elif scores["ask"] >= self.ask_threshold:
            action = "ask"
        else:
            action = "respond"
        reason = {
            "act": "执行收益最高",
            "ask": "歧义或置信度成本高于执行收益",
            "respond": "对话/解释收益最高",
            "explore": "先补充观察收益最高",
        }[action]
        return UtilityDecision(action, scores[action], reason, options)

    def observe_feedback(self, action: str, *, accepted: bool,
                         components: dict[str, float] | None = None,
                         context: str = "",
                         deep_vector: list[float] | None = None) -> dict:
        result = {}
        if self.learner is not None:
            result["learner"] = self.learner.observe(
                action, accepted=accepted, components=components or {},
                context=context)
        if self.deep is not None:
            import numpy as np
            vector = np.asarray(deep_vector, dtype=np.float64) if deep_vector else None
            if vector is not None and vector.size == 8:
                result["deep"] = self.deep.update(
                    vector, action, 1.0 if accepted else -1.0)
        return result


def _context_key(intent: Intent, ambiguity: float, risk_tolerance: float) -> str:
    kind = "chat" if intent.kind is IntentKind.CHAT else (
        "action" if intent.kind in _ACTIONABLE else "unknown")
    amb = "high" if ambiguity >= 0.5 else ("mid" if ambiguity >= 0.2 else "low")
    risk = "strict" if risk_tolerance < 0.4 else (
        "relaxed" if risk_tolerance > 0.65 else "balanced")
    return f"{kind}:{amb}:{risk}"
