"""Small numpy neural contextual bandit for act/respond/explore/ask."""
from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np

from ..sqlite_store import sqlite_connection

ACTIONS = ("act", "ask", "respond", "explore")


def features(*, confidence: float, ambiguity: float, risk: float,
             actionable: bool, chat: bool, has_tools: bool,
             risk_tolerance: float) -> np.ndarray:
    return np.asarray([
        1.0,
        1.0 if actionable else 0.0,
        1.0 if chat else 0.0,
        float(confidence),
        float(ambiguity),
        float(risk),
        1.0 if has_tools else 0.0,
        float(risk_tolerance),
    ], dtype=np.float64)


class DeepUtilityBandit:
    def __init__(self, path: str | Path, *, hidden: int = 12,
                 learning_rate: float = 0.02):
        self.path = Path(path).expanduser()
        self.hidden = max(4, int(hidden))
        self.learning_rate = float(learning_rate)
        rng = np.random.default_rng(7)
        self.w1 = rng.normal(0, 0.1, (8, self.hidden))
        self.b1 = np.zeros(self.hidden)
        self.w2 = rng.normal(0, 0.1, (self.hidden, len(ACTIONS)))
        self.b2 = np.zeros(len(ACTIONS))
        self.updates = 0
        self._ensure()
        self._load()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS deep_utility_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_ts REAL NOT NULL
                )
            """)

    def _load(self) -> None:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute("SELECT key,value FROM deep_utility_state").fetchall()
        for row in rows:
            try:
                value = json.loads(row["value"])
            except (TypeError, ValueError):
                continue
            if row["key"] == "w1":
                self.w1 = np.asarray(value, dtype=np.float64)
            elif row["key"] == "b1":
                self.b1 = np.asarray(value, dtype=np.float64)
            elif row["key"] == "w2":
                self.w2 = np.asarray(value, dtype=np.float64)
            elif row["key"] == "b2":
                self.b2 = np.asarray(value, dtype=np.float64)
            elif row["key"] == "updates":
                self.updates = int(value or 0)

    def _save(self) -> None:
        with sqlite_connection(self.path) as db:
            for key, value in (("w1", self.w1), ("b1", self.b1),
                               ("w2", self.w2), ("b2", self.b2)):
                db.execute(
                    "INSERT INTO deep_utility_state(key,value,updated_ts) "
                    "VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET "
                    "value=excluded.value,updated_ts=excluded.updated_ts",
                    (key, json.dumps(value.tolist()), time.time()))
            db.execute(
                "INSERT INTO deep_utility_state(key,value,updated_ts) "
                "VALUES('updates',?,?) ON CONFLICT(key) DO UPDATE SET "
                "value=excluded.value,updated_ts=excluded.updated_ts",
                (json.dumps(self.updates), time.time()))

    def _forward(self, x: np.ndarray):
        hidden = np.tanh(x @ self.w1 + self.b1)
        logits = hidden @ self.w2 + self.b2
        logits = logits - logits.max()
        exp = np.exp(logits)
        probs = exp / max(1e-12, exp.sum())
        return hidden, probs

    def scores(self, x: np.ndarray) -> dict[str, float]:
        _hidden, probs = self._forward(np.asarray(x, dtype=np.float64))
        return {action: float(probs[index])
                for index, action in enumerate(ACTIONS)}

    def update(self, x: np.ndarray, action: str, reward: float) -> dict:
        x = np.asarray(x, dtype=np.float64)
        hidden, probs = self._forward(x)
        index = ACTIONS.index(action) if action in ACTIONS else 0
        onehot = np.zeros(len(ACTIONS))
        onehot[index] = 1.0
        # Reward-weighted log-likelihood: positive reward raises p(action),
        # negative reward lowers it.
        dlogits = float(reward) * (onehot - probs)
        grad_w2 = np.outer(hidden, dlogits)
        grad_b2 = dlogits
        dhidden = self.w2 @ dlogits * (1.0 - hidden * hidden)
        grad_w1 = np.outer(x, dhidden)
        grad_b1 = dhidden
        self.w1 += self.learning_rate * grad_w1
        self.b1 += self.learning_rate * grad_b1
        self.w2 += self.learning_rate * grad_w2
        self.b2 += self.learning_rate * grad_b2
        self.updates += 1
        self._save()
        return {"action": action, "reward": reward,
                "probability": float(probs[index]),
                "updates": self.updates}

    def snapshot(self) -> dict:
        return {"updates": self.updates, "actions": list(ACTIONS),
                "scores_bias": self.scores(features(
                    confidence=0.5, ambiguity=0.5, risk=0.2,
                    actionable=True, chat=False, has_tools=True,
                    risk_tolerance=0.5))}
