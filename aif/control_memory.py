"""Reusable successful control plans (experience memory for GUI control).

Only successful, verified plans are stored.  A plan is reused only for the
same app/goal and screen dimensions; the executor still verifies the result and
falls back to fresh observation/planning on failure.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Iterable

from dataclasses import replace

from .control import ControlDirective, ControlPlan
from .sqlite_store import sqlite_connection


class ControlMemory:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self._ensure()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS control_workflows (
                    app TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    width INTEGER NOT NULL,
                    height INTEGER NOT NULL,
                    plan TEXT NOT NULL,
                    successes INTEGER NOT NULL DEFAULT 0,
                    failures INTEGER NOT NULL DEFAULT 0,
                    last_ts INTEGER NOT NULL,
                    PRIMARY KEY(app, goal, width, height)
                )
            """)
            columns = {row[1] for row in db.execute(
                "PRAGMA table_info(control_workflows)").fetchall()}
            if "failures" not in columns:
                db.execute("ALTER TABLE control_workflows "
                           "ADD COLUMN failures INTEGER NOT NULL DEFAULT 0")

    def remember(self, *, app: str, goal: str, width: int, height: int,
                 plan: ControlPlan) -> None:
        if not plan.directives or plan.mode != "execute":
            return
        now = int(time.time())
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT INTO control_workflows"
                "(app,goal,width,height,plan,successes,last_ts) VALUES(?,?,?,?,?,1,?) "
                "ON CONFLICT(app,goal,width,height) DO UPDATE SET "
                "plan=excluded.plan, successes=successes+1, last_ts=excluded.last_ts",
                (str(app), str(goal), int(width), int(height),
                 json.dumps(plan.as_dict(), ensure_ascii=False), now))

    def penalize(self, *, app: str, goal: str, width: int, height: int) -> None:
        with sqlite_connection(self.path) as db:
            db.execute(
                "UPDATE control_workflows SET failures=failures+1, last_ts=? "
                "WHERE app=? AND goal=? AND width=? AND height=?",
                (int(time.time()), str(app), str(goal), int(width), int(height)))

    @staticmethod
    def _tokens(value: str) -> set[str]:
        return set(re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", str(value or "").casefold()))

    def recall_similar(self, *, goal: str, width: int, height: int,
                       min_score: float = 0.45) -> ControlPlan | None:
        """Retrieve a plan from any app using token overlap (workflow recall)."""
        wanted = self._tokens(goal)
        if not wanted:
            return None
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT app,goal,plan,successes,failures,last_ts "
                "FROM control_workflows WHERE width=? AND height=? "
                "ORDER BY successes DESC, failures ASC, last_ts DESC LIMIT 80",
                (int(width), int(height))).fetchall()
        best = None
        for row in rows:
            score = len(wanted & self._tokens(row["goal"])) / max(1, len(wanted))
            if score >= min_score and (best is None or score > best[0]):
                best = (score, row)
        if best is None:
            return None
        return self._plan_from_json(str(best[1]["goal"]), str(best[1]["app"]),
                                    str(best[1]["plan"]), "跨应用工作流复用")

    def recall_any(self, *, goal: str, width: int, height: int,
                   min_score: float = 0.45) -> ControlPlan | None:
        """Recall a workflow from another resolution and rescale its coordinates."""
        wanted = self._tokens(goal)
        if not wanted:
            return None
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT app,goal,plan,width,height,successes,failures,last_ts "
                "FROM control_workflows ORDER BY successes DESC, failures ASC, "
                "last_ts DESC LIMIT 120").fetchall()
        best = None
        target_ratio = float(width) / max(1.0, float(height))
        for row in rows:
            similarity = len(wanted & self._tokens(row["goal"])) / max(1, len(wanted))
            if similarity < min_score:
                continue
            source_ratio = float(row["width"] or width) / max(
                1.0, float(row["height"] or height))
            ratio_score = min(target_ratio, source_ratio) / max(
                target_ratio, source_ratio)
            score = 0.8 * similarity + 0.2 * ratio_score
            if best is None or score > best[0]:
                best = (score, row)
        if best is None:
            return None
        plan = self._plan_from_json(str(best[1]["goal"]), str(best[1]["app"]),
                                    str(best[1]["plan"]), "跨分辨率工作流复用")
        if plan is None:
            return None
        return self._scale_plan(plan, int(best[1]["width"] or width),
                                int(best[1]["height"] or height),
                                int(width), int(height))

    @staticmethod
    def _scale_plan(plan: ControlPlan, source_width: int, source_height: int,
                    width: int, height: int) -> ControlPlan:
        if (source_width == width and source_height == height) or not source_width \
                or not source_height:
            return plan
        sx = float(width) / float(source_width)
        sy = float(height) / float(source_height)
        scaled = []
        for directive in plan.directives:
            arguments = dict(directive.arguments)
            coordinates = directive.coordinates
            if coordinates:
                coordinates = (int(coordinates[0] * sx),
                               int(coordinates[1] * sy))
                arguments["x"], arguments["y"] = coordinates
            scaled.append(replace(directive, arguments=arguments,
                                  coordinates=coordinates))
        return ControlPlan(plan.goal, plan.app, plan.mode, tuple(scaled),
                           plan.rationale + "；按屏幕比例缩放")

    def _plan_from_json(self, goal: str, app: str, raw: str,
                        rationale: str = "复用已验证的控制计划") -> ControlPlan | None:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        directives = []
        for item in data.get("directives") or []:
            if not isinstance(item, dict):
                continue
            coords = item.get("coordinates")
            directives.append(ControlDirective(
                str(item.get("id") or "step"),
                str(item.get("instruction") or ""),
                str(item.get("action") or "tap"),
                str(item.get("target") or ""),
                dict(item.get("arguments") or {}),
                dict(item.get("expected") or {}),
                float(item.get("confidence") or 0.6),
                tuple(coords) if isinstance(coords, list) and len(coords) == 2 else None))
        if not directives:
            return None
        return ControlPlan(str(goal), str(app), "execute", tuple(directives), rationale)

    def expire(self, ttl_days: float) -> int:
        if ttl_days <= 0:
            return 0
        cutoff = int(time.time() - float(ttl_days) * 86400)
        with sqlite_connection(self.path) as db:
            cursor = db.execute("DELETE FROM control_workflows WHERE last_ts < ?",
                                (cutoff,))
            return max(0, cursor.rowcount)

    def recall(self, *, app: str, goal: str, width: int,
               height: int) -> ControlPlan | None:
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute(
                "SELECT plan FROM control_workflows WHERE app=? AND goal=? "
                "AND width=? AND height=? ORDER BY successes DESC, last_ts DESC LIMIT 1",
                (str(app), str(goal), int(width), int(height))).fetchone()
        if row is None:
            return None
        return self._plan_from_json(str(goal), str(app), str(row["plan"]))
