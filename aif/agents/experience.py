"""Structured trajectories and experience mining (UFO experience/learner style)."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..memory_hub import MemoryHub

_TABLE = """
CREATE TABLE IF NOT EXISTS agent_trajectories (
    record_id TEXT PRIMARY KEY,
    agent_key TEXT NOT NULL DEFAULT '',
    goal TEXT NOT NULL DEFAULT '',
    steps TEXT NOT NULL DEFAULT '[]',
    outcome TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
"""


@dataclass
class Trajectory:
    record_id: str
    agent_key: str = ""
    goal: str = ""
    steps: list[dict] = field(default_factory=list)
    outcome: dict[str, Any] = field(default_factory=dict)
    created_at: float = 0.0

    def as_dict(self) -> dict:
        return {"record_id": self.record_id, "agent_key": self.agent_key,
                "goal": self.goal, "steps": list(self.steps),
                "outcome": dict(self.outcome), "created_at": self.created_at}


class TrajectoryStore:
    """Append-only replay log in the unified memory table."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.hub = MemoryHub(self.path)

    def close(self) -> None:
        # MemoryHub owns short-lived SQLite connections; nothing to keep open.
        return None

    def append(self, trajectory: Trajectory) -> None:
        self.hub.put(
            "trajectory", "agent", trajectory.record_id,
            json.dumps(trajectory.as_dict(), ensure_ascii=False),
            source="agent", confidence=0.8,
            meta={"agent_key": trajectory.agent_key,
                  "goal": trajectory.goal,
                  "created_at": trajectory.created_at or time.time()},
        )

    def recent(self, limit: int = 20) -> list[Trajectory]:
        rows = self.hub.recent("trajectory", limit=max(1, int(limit)))
        result = []
        for row in rows:
            value = json.loads(row.value or "{}")
            result.append(Trajectory(
                str(value.get("record_id") or row.key),
                str(value.get("agent_key") or ""),
                str(value.get("goal") or ""),
                list(value.get("steps") or []),
                dict(value.get("outcome") or {}),
                float(value.get("created_at") or row.updated_at)))
        return result


class ExperienceMiner:
    """Derive a few general rules from recent trajectories, deterministically."""

    def mine(self, trajectories: list[Trajectory], *, limit: int = 3) -> list[dict]:
        grouped: dict[str, list[Trajectory]] = {}
        for trajectory in trajectories:
            key = trajectory.agent_key or "generic"
            grouped.setdefault(key, []).append(trajectory)
        rules: list[dict] = []
        for key, items in grouped.items():
            actions: dict[str, int] = {}
            successes = 0
            for item in items:
                if str((item.outcome or {}).get("status") or "").lower() in ("ok", "succeeded"):
                    successes += 1
                for step in item.steps:
                    action = str(step.get("action") or step.get("capability") or "")
                    if action:
                        actions[action] = actions.get(action, 0) + 1
            if not actions:
                continue
            top = sorted(actions.items(), key=lambda pair: pair[1], reverse=True)[0]
            rules.append({
                "key": f"experience:{key}:{top[0]}",
                "value": f"{key} 常用 {top[0]}（{top[1]} 次），近期成功 {successes}/{len(items)}",
                "sources": [item.record_id for item in items[:3]],
            })
        return rules[:max(1, int(limit))]
