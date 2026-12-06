"""Long-lived cognitive core: goals, working memory and turn decisions.

The turn engine remains the executor.  This core owns what survives a turn:
the active goal, recent lessons, blockers and the decision to act, answer,
explore or ask the user a clarifying question.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..protocol import Intent, IntentKind
from .utility import UtilityPolicy
from ..sqlite_store import sqlite_connection

_DEICTIC = re.compile(
    r"(?:打开|关闭|操作|处理)\s*(?:它|这个|那个|当前应用|当前窗口)|"
    r"\b(?:open|close|handle|use)\s+(?:it|this|that)\b", re.I)
_FOLLOWUP = re.compile(r"^(?:继续|接着|然后|下一步|好|可以|是的|对|"
                       r"continue|next|yes|ok)\b", re.I)
_VAGUE = re.compile(r"(处理一下|弄一下|搞一下|帮我弄|帮我处理|看看这个|"
                    r"这个怎么样|随便弄|do something|handle this)", re.I)


@dataclass
class Goal:
    goal_id: str
    session_id: str
    text: str
    status: str = "active"      # active | blocked | done | failed | superseded
    parent_id: str = ""
    attempts: int = 0
    blockers: list[str] = field(default_factory=list)
    lessons: list[str] = field(default_factory=list)
    created_ts: float = field(default_factory=time.time)
    updated_ts: float = field(default_factory=time.time)

    def as_dict(self) -> dict[str, Any]:
        return {"goal_id": self.goal_id, "session_id": self.session_id,
                "text": self.text, "status": self.status,
                "parent_id": self.parent_id, "attempts": self.attempts,
                "blockers": list(self.blockers), "lessons": list(self.lessons),
                "created_ts": self.created_ts, "updated_ts": self.updated_ts}


@dataclass(frozen=True)
class CognitiveDecision:
    action: str                # act | respond | explore | ask
    confidence: float
    reason: str
    clarification: str = ""
    goal: Goal | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"action": self.action, "confidence": round(self.confidence, 3),
                "reason": self.reason, "clarification": self.clarification,
                "goal": self.goal.as_dict() if self.goal else None}


class CognitiveStore:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self._ensure()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS cognitive_goals (
                    goal_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    text TEXT NOT NULL,
                    status TEXT NOT NULL,
                    parent_id TEXT NOT NULL DEFAULT '',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    blockers TEXT NOT NULL DEFAULT '[]',
                    lessons TEXT NOT NULL DEFAULT '[]',
                    created_ts REAL NOT NULL,
                    updated_ts REAL NOT NULL
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS idx_cognitive_goals_session "
                       "ON cognitive_goals(session_id, updated_ts)")
            db.execute("""
                CREATE TABLE IF NOT EXISTS cognitive_lessons (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    goal_id TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL,
                    text TEXT NOT NULL,
                    created_ts REAL NOT NULL
                )
            """)

    def save_goal(self, goal: Goal) -> None:
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT OR REPLACE INTO cognitive_goals"
                "(goal_id,session_id,text,status,parent_id,attempts,blockers,"
                "lessons,created_ts,updated_ts) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (goal.goal_id, goal.session_id, goal.text, goal.status,
                 goal.parent_id, goal.attempts,
                 json.dumps(goal.blockers, ensure_ascii=False),
                 json.dumps(goal.lessons, ensure_ascii=False),
                 goal.created_ts, goal.updated_ts))

    def get_goal(self, goal_id: str) -> Goal | None:
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute("SELECT * FROM cognitive_goals WHERE goal_id=?",
                             (str(goal_id),)).fetchone()
        return self._goal(row) if row is not None else None

    def active_goal(self, session_id: str) -> Goal | None:
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute(
                "SELECT * FROM cognitive_goals WHERE session_id=? "
                "AND status IN ('active','blocked') ORDER BY updated_ts DESC LIMIT 1",
                (str(session_id),)).fetchone()
        return self._goal(row) if row is not None else None

    def goals(self, session_id: str, limit: int = 20) -> list[Goal]:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT * FROM cognitive_goals WHERE session_id=? "
                "ORDER BY updated_ts DESC LIMIT ?",
                (str(session_id), max(1, int(limit)))).fetchall()
        return [self._goal(row) for row in rows]

    def expire(self, ttl_days: float) -> int:
        if ttl_days <= 0:
            return 0
        cutoff = time.time() - float(ttl_days) * 86400
        with sqlite_connection(self.path) as db:
            goals = db.execute(
                "DELETE FROM cognitive_goals WHERE updated_ts < ? AND "
                "status IN ('done','failed','superseded')", (cutoff,)).rowcount
            lessons = db.execute(
                "DELETE FROM cognitive_lessons WHERE created_ts < ?",
                (cutoff,)).rowcount
            return max(0, goals) + max(0, lessons)

    def lesson(self, session_id: str, goal_id: str, kind: str, text: str) -> None:
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT INTO cognitive_lessons(session_id,goal_id,kind,text,"
                "created_ts) VALUES(?,?,?,?,?)",
                (str(session_id), str(goal_id), str(kind), str(text)[:1000],
                 time.time()))

    def lessons(self, session_id: str, limit: int = 8) -> list[dict]:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT * FROM cognitive_lessons WHERE session_id=? "
                "ORDER BY created_ts DESC LIMIT ?",
                (str(session_id), max(1, int(limit)))).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _goal(row) -> Goal:
        return Goal(
            goal_id=str(row["goal_id"]), session_id=str(row["session_id"]),
            text=str(row["text"]), status=str(row["status"]),
            parent_id=str(row["parent_id"] or ""),
            attempts=int(row["attempts"] or 0),
            blockers=list(_json(row["blockers"], [])),
            lessons=list(_json(row["lessons"], [])),
            created_ts=float(row["created_ts"] or 0),
            updated_ts=float(row["updated_ts"] or 0))


class CognitiveCore:
    def __init__(self, path: str | Path, *, user_model: Any = None,
                 utility_policy: UtilityPolicy | None = None):
        self.store = CognitiveStore(path)
        self.user_model = user_model
        self.utility = utility_policy or UtilityPolicy()

    def begin_turn(self, session_id: str, text: str) -> Goal:
        text = str(text or "").strip()
        current = self.store.active_goal(session_id)
        if current is not None and (
                _FOLLOWUP.search(text)
                or (len(text) <= 12 and current.status == "blocked")):
            current.text = text or current.text
            current.updated_ts = time.time()
            self.store.save_goal(current)
            return current
        if current is not None:
            current.status = "superseded"
            current.updated_ts = time.time()
            self.store.save_goal(current)
        goal = Goal("goal_" + uuid.uuid4().hex[:16], session_id,
                    text or "未命名目标")
        self.store.save_goal(goal)
        return goal

    def decide(self, *, text: str, intent: Intent, context: Any,
               goal: Goal) -> CognitiveDecision:
        text = str(text or "").strip()
        if not text:
            return CognitiveDecision("ask", 0.3, "缺少用户目标",
                                     "你想让我完成什么？", goal)
        if _DEICTIC.search(text) and not (
                getattr(context, "active_app", "") or
                getattr(context, "active_window", "")):
            return CognitiveDecision(
                "ask", 0.4, "指代对象无法解析",
                "你指的是哪个应用或窗口？", goal)
        if (intent.kind in (IntentKind.OPEN_APP, IntentKind.APP_TASK)
                and text.casefold() in ("打开", "open", "打开它", "open it")
                and not (getattr(context, "active_app", "") or
                         getattr(context, "active_window", ""))):
            return CognitiveDecision(
                "ask", 0.35, "缺少打开目标", "你想打开哪个应用？", goal)
        if intent.confidence < 0.3 and intent.kind is IntentKind.UNKNOWN:
            return CognitiveDecision(
                "ask", 0.3, "意图置信度过低",
                "你是想聊天，还是让我执行一个操作？", goal)
        if _VAGUE.search(text) and not (
                getattr(context, "active_app", "") or
                getattr(context, "active_window", "")):
            return CognitiveDecision(
                "ask", 0.4, "目标过于模糊",
                "你具体想处理哪个对象，达到什么结果？", goal)
        if intent.kind is IntentKind.CHAT:
            return CognitiveDecision("respond", max(0.5, intent.confidence),
                                     "对话/解释收益最高", goal=goal)
        ambiguity = 0.0
        if intent.confidence < 0.5:
            ambiguity += 0.45
        if not (getattr(context, "active_app", "") or
                getattr(context, "active_window", "")):
            ambiguity += 0.15
        if any(word in text.casefold() for word in ("一下", "处理", "看看", "弄")):
            ambiguity += 0.2
        risk_tolerance = 0.5
        if self.user_model is not None:
            try:
                risk_tolerance = self.user_model.risk_tolerance()
            except Exception:
                pass
        utility = self.utility.choose(
            text=text, intent=intent, goal=goal,
            ambiguity=min(1.0, ambiguity), has_tools=True,
            risk_tolerance=risk_tolerance)
        reason = utility.reason
        confidence = max(0.3, min(0.95, utility.utility))
        if utility.action == "ask":
            return CognitiveDecision(
                "ask", confidence, reason,
                "我需要再确认一下你的具体目标。", goal)
        if utility.action == "explore":
            return CognitiveDecision("explore", confidence, reason, goal=goal)
        if utility.action == "respond":
            return CognitiveDecision("respond", confidence, reason, goal=goal)
        return CognitiveDecision("act", confidence, reason, goal=goal)

    def finish(self, *, session_id: str, goal: Goal,
               status: str, error: str = "", reply: str = "") -> Goal:
        goal.attempts += 1
        goal.status = {
            "succeeded": "done", "done": "done",
            "failed": "failed", "cancelled": "failed",
            "paused": "blocked", "uncertain": "blocked",
        }.get(str(status or "").lower(), goal.status)
        if error:
            goal.blockers = list(dict.fromkeys(goal.blockers + [error[:300]]))
            self.store.lesson(session_id, goal.goal_id, "failure", error)
        elif goal.status == "done" and reply:
            self.store.lesson(session_id, goal.goal_id, "success",
                              reply[:300])
        goal.updated_ts = time.time()
        self.store.save_goal(goal)
        return goal

    def observe_feedback(self, action: str, *, accepted: bool,
                          components: dict[str, float] | None = None,
                          context: str = "",
                          deep_vector: list[float] | None = None) -> dict:
        return {"ok": True, **self.utility.observe_feedback(
            action, accepted=accepted, components=components,
            context=context, deep_vector=deep_vector)}

    def context(self, session_id: str) -> dict:
        active = self.store.active_goal(session_id)
        return {"active_goal": active.as_dict() if active else None,
                "recent_goals": [goal.as_dict() for goal in
                                 self.store.goals(session_id, limit=6)],
                "lessons": self.store.lessons(session_id, limit=8)}


def _json(value: Any, default: Any) -> Any:
    try:
        parsed = json.loads(value or "")
    except (TypeError, ValueError):
        return default
    return parsed if isinstance(parsed, type(default)) else default
