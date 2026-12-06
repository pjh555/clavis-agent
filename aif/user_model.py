"""Lightweight long-term user model built on PreferenceStore.

It is deliberately explicit and inspectable: the model stores named preferences
(risk tolerance, interruption tolerance, download consent, voice style) rather
than inferring a hidden personality.
"""
from __future__ import annotations

from pathlib import Path

from .preferences import PreferenceStore

_DEFAULTS = {
    "risk_tolerance": "balanced",
    "download_consent": "ask",
    "interruption": "balanced",
    "voice_style": "brief",
    "prefer_speed": "balanced",
}


class UserModel:
    def __init__(self, path: str | Path):
        self.preferences = PreferenceStore(path)
        self.path = Path(path).expanduser()

    def get(self, key: str) -> str:
        values = self.preferences.scores("user", key)
        if not values:
            return _DEFAULTS.get(key, "")
        return max(values, key=values.get)

    def set(self, key: str, value: str, *, weight: float = 1.0) -> None:
        self.preferences.observe("user", key, value, weight=weight)

    def observe_feedback(self, kind: str, accepted: bool) -> None:
        self.preferences.observe("feedback", kind,
                                 "accepted" if accepted else "ignored",
                                 weight=1.0)

    def acceptance_rate(self, kind: str) -> float:
        scores = self.preferences.scores("feedback", kind,
                                         ["accepted", "ignored"])
        total = scores.get("accepted", 0.0) + scores.get("ignored", 0.0)
        return scores.get("accepted", 0.0) / total if total else 0.5

    def risk_tolerance(self) -> float:
        value = self.get("risk_tolerance")
        return {"strict": 0.2, "balanced": 0.5, "relaxed": 0.8}.get(value, 0.5)

    def should_confirm(self, category: str) -> bool:
        if category in ("download", "subscription", "purchase", "privacy",
                        "publish", "account", "destructive"):
            return self.get("download_consent") != "allow" if category == "download" \
                else True
        return False

    def snapshot(self) -> dict:
        return {"ok": True, "preferences": {
            key: self.get(key) for key in _DEFAULTS},
            "acceptance": {
                kind: round(self.acceptance_rate(kind), 3)
                for kind in ("proactive", "suggestion", "voice")},
            "risk_tolerance": self.risk_tolerance()}
