"""Dueling double-DQN with replay, target network and offline warm start."""
from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from ..sqlite_store import sqlite_connection

ACTIONS = ("act", "ask", "respond", "explore")
INPUT_SIZE = 8


@dataclass(frozen=True)
class Transition:
    state: tuple[float, ...]
    action: str
    reward: float
    next_state: tuple[float, ...]
    done: bool = False


class ReplayBuffer:
    def __init__(self, capacity: int = 2048):
        self.capacity = max(16, int(capacity))
        self.items: list[Transition] = []

    def add(self, transition: Transition) -> None:
        self.items.append(transition)
        if len(self.items) > self.capacity:
            self.items = self.items[-self.capacity:]

    def sample(self, batch: int, *, seed: int | None = None) -> list[Transition]:
        if not self.items:
            return []
        rng = random.Random(seed)
        return rng.sample(self.items, min(max(1, int(batch)), len(self.items)))


def _relu(value: np.ndarray) -> np.ndarray:
    return np.maximum(0.0, value)


class DQNPolicy:
    """A small but real dueling double-DQN.

    The previous implementation was a single hidden-layer Q network trained
    with vanilla targets.  This version keeps the same public API but adds:

    - configurable multi-layer trunk
    - dueling value / advantage streams
    - double-DQN target selection
    - Huber loss and gradient clipping
    - Adam updates
    - architecture-aware persistence
    """

    def __init__(self, path: str | Path, *, hidden: int = 64,
                 layers: int = 2, learning_rate: float = 0.001,
                 gamma: float = 0.95):
        self.path = Path(path).expanduser()
        self.hidden = max(8, int(hidden))
        self.layers = max(1, int(layers))
        self.learning_rate = float(learning_rate)
        self.gamma = float(gamma)
        self.updates = 0
        self.optimizer_steps = 0
        self.warm_started = False
        self.buffer = ReplayBuffer()
        self._ensure()
        self._load_arch()
        self._initialize()
        self._load()

    # -- parameters -----------------------------------------------------
    def _initialize(self) -> None:
        rng = np.random.default_rng(11)
        self.trunk = []
        previous = INPUT_SIZE
        for _ in range(self.layers):
            scale = np.sqrt(2.0 / max(1, previous))
            self.trunk.append({
                "w": rng.normal(0, scale, (previous, self.hidden)),
                "b": np.zeros(self.hidden),
            })
            previous = self.hidden
        self.value_w = rng.normal(0, 0.05, (self.hidden, 1))
        self.value_b = np.zeros(1)
        self.advantage_w = rng.normal(0, 0.05, (self.hidden, len(ACTIONS)))
        self.advantage_b = np.zeros(len(ACTIONS))
        self._target = self._copy_online()
        self._adam_m = {name: np.zeros_like(array)
                        for name, array in self._named_online().items()}
        self._adam_v = {name: np.zeros_like(array)
                        for name, array in self._named_online().items()}

    def _named_online(self) -> dict[str, np.ndarray]:
        values = {}
        for index, layer in enumerate(self.trunk):
            values[f"trunk_w{index}"] = layer["w"]
            values[f"trunk_b{index}"] = layer["b"]
        values["value_w"] = self.value_w
        values["value_b"] = self.value_b
        values["advantage_w"] = self.advantage_w
        values["advantage_b"] = self.advantage_b
        return values

    def _named_target(self) -> dict[str, np.ndarray]:
        return self._target

    def _copy_online(self) -> dict[str, np.ndarray]:
        return {name: np.array(array, copy=True)
                for name, array in self._named_online().items()}

    def _sync_target(self) -> None:
        self._target = self._copy_online()

    # -- persistence ----------------------------------------------------
    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS rl_state (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_ts REAL NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS rl_transitions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    state TEXT NOT NULL, action TEXT NOT NULL,
                    reward REAL NOT NULL, next_state TEXT NOT NULL,
                    done INTEGER NOT NULL, created_ts REAL NOT NULL
                )
            """)

    def _load_arch(self) -> None:
        self._arch_matches = False
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute(
                "SELECT value FROM rl_state WHERE key='arch'").fetchone()
        if row is None:
            return
        try:
            arch = json.loads(row["value"])
        except (TypeError, ValueError):
            return
        if arch.get("input") != INPUT_SIZE or arch.get("actions") != len(ACTIONS):
            return
        self.hidden = max(8, int(arch.get("hidden") or self.hidden))
        self.layers = max(1, int(arch.get("layers") or self.layers))
        self._arch_matches = True

    def _load(self) -> None:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute("SELECT key,value FROM rl_state").fetchall()
            transitions = db.execute(
                "SELECT * FROM rl_transitions ORDER BY id").fetchall()
        for row in rows:
            try:
                value = json.loads(row["value"])
            except (TypeError, ValueError):
                continue
            if row["key"] == "online" and isinstance(value, dict):
                self._restore_named(value, target=False)
            elif row["key"] == "target" and isinstance(value, dict):
                self._restore_named(value, target=True)
            elif row["key"] == "updates":
                self.updates = int(value or 0)
            elif row["key"] == "optimizer_steps":
                self.optimizer_steps = int(value or 0)
            elif row["key"] == "warm_started":
                self.warm_started = bool(value)
        if not self._arch_matches:
            # Legacy single-hidden-layer state is incompatible with the
            # dueling network; keep the replay rows but retrain the new model.
            self.updates = 0
            self.optimizer_steps = 0
            self.warm_started = False
        for row in transitions:
            self.buffer.add(Transition(
                tuple(json.loads(row["state"])), str(row["action"]),
                float(row["reward"]), tuple(json.loads(row["next_state"])),
                bool(row["done"])))

    def _restore_named(self, values: dict, *, target: bool) -> None:
        restored = {}
        for name, array in self._named_online().items():
            raw = values.get(name)
            if raw is None:
                continue
            candidate = np.asarray(raw, dtype=np.float64)
            if candidate.shape == array.shape:
                restored[name] = candidate
        if target:
            self._target.update(restored)
            return
        for name, array in restored.items():
            if name.startswith("trunk_w"):
                self.trunk[int(name.removeprefix("trunk_w"))]["w"] = array
            elif name.startswith("trunk_b"):
                self.trunk[int(name.removeprefix("trunk_b"))]["b"] = array
            elif name == "value_w":
                self.value_w = array
            elif name == "value_b":
                self.value_b = array
            elif name == "advantage_w":
                self.advantage_w = array
            elif name == "advantage_b":
                self.advantage_b = array

    def _save(self) -> None:
        online = {name: array.tolist()
                  for name, array in self._named_online().items()}
        arch = {"input": INPUT_SIZE, "actions": len(ACTIONS),
                "hidden": self.hidden, "layers": self.layers,
                "dueling": True, "double": True}
        target = {name: array.tolist()
                  for name, array in self._named_target().items()}
        with sqlite_connection(self.path) as db:
            for key, value in (
                    ("arch", arch), ("online", online), ("target", target),
                    ("updates", self.updates),
                    ("optimizer_steps", self.optimizer_steps),
                    ("warm_started", self.warm_started)):
                db.execute(
                    "INSERT INTO rl_state(key,value,updated_ts) VALUES(?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
                    "updated_ts=excluded.updated_ts",
                    (key, json.dumps(value), time.time()))

    # -- forward / inference -------------------------------------------
    def _forward(self, state, *, target: bool = False):
        state = np.atleast_2d(np.asarray(state, dtype=np.float64))
        params = self._named_target() if target else self._named_online()
        hidden = state
        activations = [hidden]
        pre_activations = []
        for index in range(self.layers):
            pre = hidden @ params[f"trunk_w{index}"] + params[f"trunk_b{index}"]
            pre_activations.append(pre)
            hidden = _relu(pre)
            activations.append(hidden)
        value = hidden @ params["value_w"] + params["value_b"]
        advantage = hidden @ params["advantage_w"] + params["advantage_b"]
        q = value + advantage - advantage.mean(axis=1, keepdims=True)
        return {"hidden": hidden, "q": q, "value": value,
                "advantage": advantage, "activations": activations,
                "pre_activations": pre_activations}

    def q_values(self, state) -> dict[str, float]:
        values = self._forward(state)["q"][0]
        return {action: float(values[index])
                for index, action in enumerate(ACTIONS)}

    def act(self, state, *, epsilon: float = 0.1) -> str:
        if random.random() < max(0.0, min(1.0, epsilon)):
            return random.choice(ACTIONS)
        values = self.q_values(state)
        return max(values, key=values.get)

    def snapshot(self) -> dict:
        return {"updates": self.updates,
                "optimizer_steps": self.optimizer_steps,
                "hidden": self.hidden, "layers": self.layers,
                "dueling": True, "double": True,
                "actions": list(ACTIONS)}

    # -- training -------------------------------------------------------
    def add_transition(self, transition: Transition) -> None:
        self.buffer.add(transition)
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT INTO rl_transitions(state,action,reward,next_state,done,"
                "created_ts) VALUES(?,?,?,?,?,?)",
                (json.dumps(list(transition.state)), transition.action,
                 float(transition.reward),
                 json.dumps(list(transition.next_state)),
                 1 if transition.done else 0, time.time()))

    @staticmethod
    def _huber(error: float) -> tuple[float, float]:
        if abs(error) <= 1.0:
            return 0.5 * error * error, error
        return abs(error) - 0.5, 1.0 if error > 0 else -1.0

    def _apply(self, gradients: dict[str, np.ndarray]) -> None:
        self.optimizer_steps += 1
        beta1, beta2 = 0.9, 0.999
        correction1 = 1.0 - beta1 ** self.optimizer_steps
        correction2 = 1.0 - beta2 ** self.optimizer_steps
        for name, gradient in gradients.items():
            gradient = np.clip(gradient, -5.0, 5.0)
            moment = self._adam_m[name]
            velocity = self._adam_v[name]
            moment[...] = beta1 * moment + (1.0 - beta1) * gradient
            velocity[...] = beta2 * velocity + (1.0 - beta2) * gradient * gradient
            update = (self.learning_rate * (moment / correction1) /
                      (np.sqrt(velocity / correction2) + 1e-8))
            self._named_online()[name][...] -= update

    def train_step(self, batch_size: int = 32, *, seed: int | None = None) -> dict:
        batch = self.buffer.sample(batch_size, seed=seed)
        if not batch:
            return {"loss": 0.0, "updates": self.updates, "batch": 0}
        losses = []
        for item in batch:
            state = np.asarray(item.state, dtype=np.float64)
            next_state = np.asarray(item.next_state, dtype=np.float64)
            online = self._forward(state)
            next_online = self._forward(next_state)
            next_target = self._forward(next_state, target=True)
            next_action = int(np.argmax(next_online["q"][0]))
            bootstrap = 0.0 if item.done else (
                self.gamma * float(next_target["q"][0][next_action]))
            target = float(item.reward) + bootstrap
            action_index = ACTIONS.index(item.action)
            error = float(online["q"][0][action_index]) - target
            loss, gradient = self._huber(error)
            losses.append(loss)

            grad_q = np.zeros(len(ACTIONS))
            grad_q[action_index] = gradient
            grad_value = float(grad_q.sum())
            grad_advantage = grad_q - grad_q.mean()
            hidden = online["hidden"][0]
            gradients = {
                "value_w": hidden[:, None] * grad_value,
                "value_b": np.asarray([grad_value]),
                "advantage_w": hidden[:, None] * grad_advantage[None, :],
                "advantage_b": grad_advantage,
            }
            grad_hidden = (grad_value * self.value_w[:, 0] +
                           self.advantage_w @ grad_advantage)
            for index in reversed(range(self.layers)):
                pre = online["pre_activations"][index][0]
                grad_pre = grad_hidden * (pre > 0).astype(np.float64)
                previous = online["activations"][index][0]
                gradients[f"trunk_w{index}"] = previous[:, None] * grad_pre
                gradients[f"trunk_b{index}"] = grad_pre
                grad_hidden = self.trunk[index]["w"] @ grad_pre
            self._apply(gradients)
            self.updates += 1
        if self.updates % 10 == 0:
            self._sync_target()
        self._save()
        return {"loss": sum(losses) / len(losses), "updates": self.updates,
                "batch": len(batch)}

    def train(self, *, epochs: int = 1, batch_size: int = 32,
              seed: int | None = None) -> dict:
        history = [self.train_step(
            batch_size, seed=None if seed is None else seed + index)
            for index in range(max(1, int(epochs)))]
        return {"epochs": len(history), "last": history[-1],
                "avg_loss": sum(item["loss"] for item in history) / len(history)}

    def warm_start(self) -> dict:
        """Seed the policy from rule-based choices before any live feedback."""
        if self.warm_started:
            return {"skipped": True, "updates": self.updates,
                    "buffer": len(self.buffer.items)}
        templates = (
            ({"confidence": 0.95, "ambiguity": 0.05, "risk": 0.25,
              "actionable": True, "chat": False, "has_tools": True,
              "risk_tolerance": 0.5}, "act"),
            ({"confidence": 0.90, "ambiguity": 0.70, "risk": 0.25,
              "actionable": True, "chat": False, "has_tools": True,
              "risk_tolerance": 0.5}, "ask"),
            ({"confidence": 0.95, "ambiguity": 0.05, "risk": 0.05,
              "actionable": False, "chat": True, "has_tools": True,
              "risk_tolerance": 0.5}, "respond"),
            ({"confidence": 0.20, "ambiguity": 0.10, "risk": 0.05,
              "actionable": False, "chat": False, "has_tools": True,
              "risk_tolerance": 0.5}, "explore"),
            ({"confidence": 0.75, "ambiguity": 0.90, "risk": 0.25,
              "actionable": True, "chat": False, "has_tools": True,
              "risk_tolerance": 0.5}, "ask"),
            ({"confidence": 0.60, "ambiguity": 0.05, "risk": 0.05,
              "actionable": False, "chat": True, "has_tools": False,
              "risk_tolerance": 0.5}, "respond"),
        )
        rng = np.random.default_rng(5)
        for _ in range(20):
            for template, action in templates:
                state = tuple(float(template[key] + rng.normal(0, 0.02))
                              for key in ("confidence", "ambiguity", "risk",
                                          "actionable", "chat", "has_tools",
                                          "risk_tolerance"))
                vector = (1.0, state[3], state[4], state[0], state[1],
                          state[2], state[5], state[6])
                for candidate in ACTIONS:
                    self.add_transition(Transition(
                        vector, candidate,
                        1.0 if candidate == action else -1.0,
                        vector, True))
        result = self.train(epochs=120, batch_size=32, seed=5)
        self.warm_started = True
        self._save()
        return {"skipped": False, **result}
