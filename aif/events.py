"""L2 - Device Fabric & Data Runtime.

A single SQLite database is the durable substrate for device identity,
sessions, AIP events, intents, tasks and long-term memory.  FTS5 gives the
context graph a cheap lexical recall path; embeddings can be added later
without changing callers.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from .protocol import (
    ActionPlan, AgentDefinition, Feedback, InputEvent, Intent, ObjectReference,
    Task, TaskStatus, TerminalKind, to_jsonable,
)
from .redact import redact_value
from . import state_sql
from .sqlite_store import transaction


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS devices (
    device_id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    terminal TEXT NOT NULL DEFAULT 'desktop',
    platform TEXT NOT NULL DEFAULT '',
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    meta TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL DEFAULT '',
    terminal TEXT NOT NULL DEFAULT 'desktop',
    title TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    meta TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS session_messages (
    session_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    data TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    PRIMARY KEY (session_id, seq)
);

CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL DEFAULT '',
    device_id TEXT NOT NULL DEFAULT '',
    modality TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT '',
    ts_ns INTEGER NOT NULL,
    received REAL NOT NULL,
    confidence REAL NOT NULL DEFAULT 1.0,
    context_id TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS events_session_time ON events(session_id, ts_ns);

CREATE TABLE IF NOT EXISTS intents (
    intent_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL DEFAULT '',
    event_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 0,
    utterance TEXT NOT NULL DEFAULT '',
    slots TEXT NOT NULL DEFAULT '{}',
    objects TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL DEFAULT '',
    device_id TEXT NOT NULL DEFAULT '',
    goal TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'created',
    plan TEXT NOT NULL DEFAULT '{}',
    result TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status, updated_at);

CREATE TABLE IF NOT EXISTS task_steps (
    task_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    capability TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    arguments TEXT NOT NULL DEFAULT '{}',
    result TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL DEFAULT '',
    finished_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (task_id, step_id)
);

CREATE TABLE IF NOT EXISTS feedback (
    feedback_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT 'text',
    payload TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS memories (
    rowid INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id TEXT NOT NULL UNIQUE,
    session_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'fact',
    key TEXT NOT NULL DEFAULT '',
    value TEXT NOT NULL DEFAULT '',
    meta TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    key, value, content='memories', content_rowid='rowid'
);
CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, key, value) VALUES (new.rowid, new.key, new.value);
END;
CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, key, value)
    VALUES ('delete', old.rowid, old.key, old.value);
END;
CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, key, value)
    VALUES ('delete', old.rowid, old.key, old.value);
    INSERT INTO memories_fts(rowid, key, value) VALUES (new.rowid, new.key, new.value);
END;

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    risk TEXT NOT NULL DEFAULT '',
    allowed INTEGER NOT NULL DEFAULT 1,
    detail TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS agent_definitions (
    agent_id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_ts REAL NOT NULL,
    updated_ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS agent_definitions_updated
    ON agent_definitions(updated_ts);

CREATE TABLE IF NOT EXISTS agent_events (
    event_id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    task_id TEXT NOT NULL DEFAULT '',
    plan_id TEXT NOT NULL DEFAULT '',
    node_id TEXT NOT NULL DEFAULT '',
    trace_id TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_agent_events_task
    ON agent_events(task_id, ts);
CREATE INDEX IF NOT EXISTS idx_agent_events_plan
    ON agent_events(plan_id, ts);
CREATE INDEX IF NOT EXISTS idx_agent_events_kind
    ON agent_events(kind, ts);
"""


def _query_terms(query: str) -> list[str]:
    """Tokenize a natural-language query for the LIKE fallback.

    CJK runs are expanded into overlapping 2-6 character n-grams so a sentence
    can recall a shorter stored fact without an embedding model.
    """
    raw = re.findall(r"[\w\u4e00-\u9fff]+", (query or "").lower())
    terms: list[str] = []
    for token in raw:
        if re.search(r"[\u4e00-\u9fff]", token):
            if len(token) <= 6:
                terms.append(token)
            for size in range(2, min(6, len(token)) + 1):
                for index in range(0, len(token) - size + 1):
                    terms.append(token[index:index + size])
        elif len(token) >= 3:
            terms.append(token)
    seen: set[str] = set()
    out: list[str] = []
    for term in terms:
        if term and term not in seen:
            seen.add(term)
            out.append(term)
        if len(out) >= 32:
            break
    return out


@dataclass
class DeviceRecord:
    device_id: str
    name: str
    terminal: str
    platform: str
    first_seen: float
    last_seen: float
    meta: dict


class EventStore:
    """Thread-safe SQLite-backed L2 runtime."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=15)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- devices ---------------------------------------------------------
    def upsert_device(self, device_id: str, *, name: str = "", terminal: TerminalKind | str = TerminalKind.DESKTOP,
                      platform: str = "", meta: Mapping[str, Any] | None = None) -> DeviceRecord:
        now = time.time()
        terminal_value = terminal.value if isinstance(terminal, TerminalKind) else str(terminal)
        with self._lock, transaction(self._conn):
            row = self._conn.execute("SELECT * FROM devices WHERE device_id=?", (device_id,)).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO devices(device_id,name,terminal,platform,first_seen,last_seen,meta)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (device_id, name, terminal_value, platform, now, now,
                     json.dumps(dict(meta or {}), ensure_ascii=False)),
                )
            else:
                old_meta = json.loads(row["meta"] or "{}")
                old_meta.update(dict(meta or {}))
                self._conn.execute(
                    "UPDATE devices SET name=?,terminal=?,platform=?,last_seen=?,meta=? WHERE device_id=?",
                    (name or row["name"], terminal_value or row["terminal"], platform or row["platform"],
                     now, json.dumps(old_meta, ensure_ascii=False), device_id),
                )
            row = self._conn.execute("SELECT * FROM devices WHERE device_id=?", (device_id,)).fetchone()
            return DeviceRecord(row["device_id"], row["name"], row["terminal"], row["platform"],
                                row["first_seen"], row["last_seen"], json.loads(row["meta"] or "{}"))

    def list_devices(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM devices ORDER BY last_seen DESC").fetchall()
        return [dict(row) | {"meta": json.loads(row["meta"] or "{}")} for row in rows]

    # -- sessions --------------------------------------------------------
    def upsert_session(self, session_id: str, *, device_id: str = "",
                       terminal: TerminalKind | str = TerminalKind.DESKTOP,
                       title: str = "", summary: str = "",
                       meta: Mapping[str, Any] | None = None) -> dict:
        now = time.time()
        terminal_value = terminal.value if isinstance(terminal, TerminalKind) else str(terminal)
        with self._lock, transaction(self._conn):
            row = self._conn.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO sessions(session_id,device_id,terminal,title,created_at,updated_at,summary,meta)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (session_id, device_id, terminal_value, title, now, now, summary,
                     json.dumps(dict(meta or {}), ensure_ascii=False)),
                )
            else:
                old_meta = json.loads(row["meta"] or "{}")
                old_meta.update(dict(meta or {}))
                self._conn.execute(
                    "UPDATE sessions SET device_id=?,terminal=?,title=?,updated_at=?,summary=?,meta=?"
                    " WHERE session_id=?",
                    (device_id or row["device_id"], terminal_value or row["terminal"],
                     title or row["title"], now, summary or row["summary"],
                     json.dumps(old_meta, ensure_ascii=False), session_id),
                )
            row = self._conn.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()
        return dict(row) | {"meta": json.loads(row["meta"] or "{}")}

    def get_session(self, session_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()
        if row is None:
            return None
        return dict(row) | {"meta": json.loads(row["meta"] or "{}")}

    # -- session history -------------------------------------------------
    def load_messages(self, session_id: str, limit: int = 48) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT role, content, data FROM session_messages"
                " WHERE session_id=? ORDER BY seq DESC LIMIT ?",
                (session_id, max(1, int(limit))),
            ).fetchall()
        messages: list[dict] = []
        for row in reversed(rows):
            payload = json.loads(row["data"] or "{}")
            message = dict(payload) if isinstance(payload, dict) else {}
            message.setdefault("role", row["role"])
            if not message.get("content"):
                message["content"] = row["content"]
            messages.append(message)
        return messages

    def replace_messages(self, session_id: str, messages: Iterable[Mapping[str, Any]]) -> None:
        rows = [message for message in messages if isinstance(message, Mapping)]
        now = time.time()
        with self._lock, transaction(self._conn):
            self._conn.execute("DELETE FROM session_messages WHERE session_id=?", (session_id,))
            for seq, message in enumerate(rows):
                self._conn.execute(
                    "INSERT INTO session_messages(session_id,seq,role,content,data,created_at)"
                    " VALUES(?,?,?,?,?,?)",
                    (session_id, seq, str(message.get("role") or ""),
                     str(message.get("content") or ""),
                     json.dumps(dict(message), ensure_ascii=False), now),
                )

    def append_messages(self, session_id: str, messages: Iterable[Mapping[str, Any]]) -> None:
        rows = [message for message in messages if isinstance(message, Mapping)]
        if not rows:
            return
        now = time.time()
        with self._lock, transaction(self._conn):
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), -1) AS seq FROM session_messages WHERE session_id=?",
                (session_id,),
            ).fetchone()
            seq = int(row["seq"] if row else -1)
            for message in rows:
                seq += 1
                self._conn.execute(
                    "INSERT OR REPLACE INTO session_messages"
                    "(session_id,seq,role,content,data,created_at) VALUES(?,?,?,?,?,?)",
                    (session_id, seq, str(message.get("role") or ""),
                     str(message.get("content") or ""),
                     json.dumps(dict(message), ensure_ascii=False), now),
                )

    # -- events ----------------------------------------------------------
    def append_event(self, event: InputEvent) -> None:
        with self._lock, transaction(self._conn):
            self._conn.execute(
                "INSERT OR REPLACE INTO events(event_id,session_id,device_id,modality,kind,ts_ns,received,"
                "confidence,context_id,payload) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (event.event_id, event.session_id, event.device_id, event.modality.value,
                 event.payload_type, event.monotonic_ns, time.time(), event.confidence,
                 event.context_id, json.dumps(event.to_dict(), ensure_ascii=False)),
            )

    def list_events(self, session_id: str = "", limit: int = 100) -> list[dict]:
        with self._lock:
            if session_id:
                rows = self._conn.execute(
                    "SELECT payload FROM events WHERE session_id=? ORDER BY ts_ns DESC LIMIT ?",
                    (session_id, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT payload FROM events ORDER BY ts_ns DESC LIMIT ?", (int(limit),)
                ).fetchall()
        return [json.loads(row["payload"] or "{}") for row in rows]

    # -- intents ---------------------------------------------------------
    def save_intent(self, session_id: str, event_id: str, intent: Intent) -> None:
        with self._lock, transaction(self._conn):
            self._conn.execute(
                "INSERT OR REPLACE INTO intents(intent_id,session_id,event_id,kind,confidence,utterance,"
                "slots,objects,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (intent.intent_id, session_id, event_id, intent.kind.value, intent.confidence,
                 intent.utterance, json.dumps(intent.slots, ensure_ascii=False),
                 json.dumps([to_jsonable(o) for o in intent.object_refs], ensure_ascii=False),
                 time.time()),
            )

    # -- tasks -----------------------------------------------------------
    @contextmanager
    def task_owner(self, task_id: str):
        """Try to own a task until the caller exits or its process dies."""
        database = self.path.resolve()
        directory = database.parent / (database.name + ".task-locks")
        directory.mkdir(mode=0o700, exist_ok=True)
        key = hashlib.sha256(str(task_id).encode()).hexdigest()
        with (directory / key).open("a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True

    def create_task(self, task: Task, *, replace: bool = True) -> None:
        with self._lock, transaction(self._conn):
            state_sql.create_task(self._conn, task, replace=replace)

    def update_task(self, task_id: str, *, status: TaskStatus | str | None = None,
                    result: Mapping[str, Any] | None = None, error: str | None = None,
                    plan: ActionPlan | None = None, meta: Mapping[str, Any] | None = None,
                    from_statuses: Iterable[TaskStatus] | None = None,
                    expected_updated_at: float | None = None) -> bool:
        with self._lock, transaction(self._conn):
            updated = state_sql.update_task(
                self._conn, task_id, status=status, result=result, error=error,
                plan=plan, meta=meta, from_statuses=from_statuses,
                expected_updated_at=expected_updated_at)
            return updated

    def delete_task(self, task_id: str, *,
                    purge_session: bool = False) -> bool:
        """Delete a task, its steps, task events and optionally chat history."""
        task_id = str(task_id or "")
        if not task_id:
            return False
        with self._lock, transaction(self._conn):
            row = self._conn.execute(
                "SELECT session_id FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            session_id = str(row["session_id"] or "") if row is not None else ""
            self._conn.execute("DELETE FROM task_steps WHERE task_id=?", (task_id,))
            self._conn.execute("DELETE FROM agent_events WHERE task_id=?", (task_id,))
            cursor = self._conn.execute("DELETE FROM tasks WHERE task_id=?", (task_id,))
            deleted = cursor.rowcount == 1
            if deleted and purge_session and session_id:
                self._conn.execute("DELETE FROM session_messages WHERE session_id=?",
                                   (session_id,))
            return deleted

    def delete_session_messages(self, session_id: str) -> int:
        session_id = str(session_id or "")
        if not session_id:
            return 0
        with self._lock, transaction(self._conn):
            cursor = self._conn.execute(
                "DELETE FROM session_messages WHERE session_id=?", (session_id,))
            return int(cursor.rowcount or 0)

    def task_status(self, task_id: str) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT status FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            return str(row[0]) if row else ""

    # -- Agent OS event log ---------------------------------------------
    def _append_event_locked(self, kind: str, *, task_id: str = "",
                             plan_id: str = "", node_id: str = "",
                             trace_id: str = "", payload: Mapping[str, Any] | None = None) -> dict:
        return state_sql.append_event(
            self._conn, kind, task_id=task_id, plan_id=plan_id,
            node_id=node_id, trace_id=trace_id, payload=payload)

    def append_agent_event(self, kind: str, *, task_id: str = "",
                           plan_id: str = "", node_id: str = "",
                           trace_id: str = "",
                           payload: Mapping[str, Any] | None = None) -> dict:
        with self._lock, transaction(self._conn):
            event = self._append_event_locked(
                kind, task_id=task_id, plan_id=plan_id, node_id=node_id,
                trace_id=trace_id, payload=payload)
            return event

    def list_agent_events(self, *, task_id: str = "", plan_id: str = "",
                          kinds: Iterable[str] = (),
                          limit: int = 200) -> list[dict]:
        clauses, values = [], []
        if task_id:
            clauses.append("task_id=?")
            values.append(str(task_id))
        if plan_id:
            clauses.append("plan_id=?")
            values.append(str(plan_id))
        kinds = [str(item) for item in kinds if str(item)]
        if kinds:
            clauses.append("kind IN (" + ",".join("?" for _ in kinds) + ")")
            values.extend(kinds)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM agent_events" + where +
                " ORDER BY ts ASC LIMIT ?", values + [max(1, int(limit))]
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            try:
                item["payload"] = json.loads(item.get("payload") or "{}")
            except (TypeError, ValueError):
                item["payload"] = {}
            out.append(item)
        return out

    def prune_agent_events(self, *, max_age_days: float = 30,
                           max_count: int = 50000) -> dict[str, int]:
        deleted = 0
        cutoff = time.time() - max(0.0, float(max_age_days)) * 86400
        with self._lock, transaction(self._conn):
            if max_age_days > 0:
                cursor = self._conn.execute(
                    "DELETE FROM agent_events WHERE ts < ?", (cutoff,))
                deleted += int(cursor.rowcount or 0)
            if max_count > 0:
                cursor = self._conn.execute(
                    "DELETE FROM agent_events WHERE event_id IN ("
                    "SELECT event_id FROM agent_events ORDER BY ts DESC "
                    "LIMIT -1 OFFSET ?)", (int(max_count),))
                deleted += int(cursor.rowcount or 0)
        return {"deleted": deleted}

    def count_agent_events(self, kind: str = "") -> int:
        with self._lock:
            if kind:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS n FROM agent_events WHERE kind=?",
                    (str(kind),)).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS n FROM agent_events").fetchone()
        return int(row["n"] if row is not None else 0)

    def project_task(self, task_id: str) -> dict:
        events = self.list_agent_events(task_id=task_id, limit=10000)
        state = {"task_id": task_id, "last_kind": "", "plan_id": "",
                 "status": "", "errors": []}
        for event in events:
            state["last_kind"] = event["kind"]
            if event.get("plan_id"):
                state["plan_id"] = event["plan_id"]
            if event["kind"] in ("plan.finished", "task.finished", "task.updated",
                                 "task.created"):
                status = str((event.get("payload") or {}).get("status") or "")
                if status:
                    state["status"] = status
            if event["kind"] == "failure.attributed":
                state["errors"].append(dict(event.get("payload") or {}))
        return state

    # -- declarative agent definitions ----------------------------------
    def save_agent_definition(self, agent: AgentDefinition) -> AgentDefinition:
        now = time.time()
        with self._lock, transaction(self._conn):
            row = self._conn.execute(
                "SELECT created_ts FROM agent_definitions WHERE agent_id=?",
                (agent.id,)).fetchone()
            created = float(row[0]) if row is not None else now
            self._conn.execute(
                "INSERT INTO agent_definitions(agent_id,name,description,payload,"
                "enabled,created_ts,updated_ts) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(agent_id) DO UPDATE SET name=excluded.name,"
                "description=excluded.description,payload=excluded.payload,"
                "enabled=excluded.enabled,updated_ts=excluded.updated_ts",
                (agent.id, agent.name, agent.description,
                 json.dumps(agent.to_dict(), ensure_ascii=False, default=str),
                 1 if agent.enabled else 0, created, now))
        return agent

    def get_agent_definition(self, agent_id: str) -> AgentDefinition | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM agent_definitions WHERE agent_id=?",
                (str(agent_id),)).fetchone()
        if row is None:
            return None
        try:
            return AgentDefinition.from_dict(json.loads(row["payload"] or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            return None

    def list_agent_definitions(self, *, limit: int = 100,
                               query: str = "") -> list[AgentDefinition]:
        with self._lock:
            if query:
                like = f"%{query.casefold()}%"
                rows = self._conn.execute(
                    "SELECT payload FROM agent_definitions "
                    "WHERE lower(name) LIKE ? OR lower(description) LIKE ? "
                    "ORDER BY updated_ts DESC LIMIT ?",
                    (like, like, max(1, min(500, int(limit))))).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT payload FROM agent_definitions "
                    "ORDER BY updated_ts DESC LIMIT ?",
                    (max(1, min(500, int(limit))),)).fetchall()
        out = []
        for row in rows:
            try:
                out.append(AgentDefinition.from_dict(
                    json.loads(row["payload"] or "{}")))
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
        return out

    def delete_agent_definition(self, agent_id: str) -> bool:
        with self._lock, transaction(self._conn):
            cursor = self._conn.execute(
                "DELETE FROM agent_definitions WHERE agent_id=?", (str(agent_id),))
            return cursor.rowcount == 1

    def save_step(self, task_id: str, step, *, only_running: bool = False) -> bool:
        with self._lock, transaction(self._conn):
            updated = state_sql.save_step(
                self._conn, task_id, step, only_running=only_running)
            return updated

    def get_task(self, task_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            steps = self._conn.execute(
                "SELECT * FROM task_steps WHERE task_id=? ORDER BY rowid", (task_id,)
            ).fetchall()
        if row is None:
            return None
        data = dict(row)
        data["plan"] = json.loads(data["plan"] or "{}")
        data["result"] = json.loads(data["result"] or "{}")
        data["meta"] = json.loads(data["meta"] or "{}")
        data["steps"] = [dict(step) | {"arguments": json.loads(step["arguments"] or "{}"),
                                       "result": json.loads(step["result"] or "{}")}
                         for step in steps]
        return data

    def list_tasks(self, session_id: str = "", limit: int = 50,
                   statuses: Iterable[str] | None = None) -> list[dict]:
        clauses, values = [], []
        if session_id:
            clauses.append("session_id=?")
            values.append(session_id)
        if statuses:
            status_values = list(statuses)
            clauses.append("status IN (" + ",".join("?" for _ in status_values) + ")")
            values.extend(status_values)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        values.append(int(limit))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM tasks {where} ORDER BY updated_at DESC LIMIT ?", tuple(values)
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["plan"] = json.loads(item["plan"] or "{}")
            item["result"] = json.loads(item["result"] or "{}")
            item["meta"] = json.loads(item["meta"] or "{}")
            out.append(item)
        return out

    # -- feedback --------------------------------------------------------
    def save_feedback(self, session_id: str, task_id: str, feedback: Feedback) -> None:
        with self._lock, transaction(self._conn):
            self._conn.execute(
                "INSERT OR REPLACE INTO feedback(feedback_id,session_id,task_id,channel,payload,created_at)"
                " VALUES(?,?,?,?,?,?)",
                (feedback.feedback_id, session_id, task_id,
                 feedback.channel.value if hasattr(feedback.channel, "value") else str(feedback.channel),
                 json.dumps(feedback.to_dict(), ensure_ascii=False), time.time()),
            )
            self._append_event_locked(
                "feedback.saved", task_id=task_id,
                payload={"feedback_id": feedback.feedback_id,
                         "channel": str(feedback.channel)})

    # -- memory ----------------------------------------------------------
    def remember(self, session_id: str, key: str, value: str, *, kind: str = "fact",
                 meta: Mapping[str, Any] | None = None, dedupe: bool = False) -> str:
        from .memory_hub import MemoryHub
        record_id = MemoryHub(self.path).put(
            "context", kind, key, value, session_id=session_id,
            source="event-store", confidence=0.7, meta=meta)
        return f"mem_{record_id}"

    def recall(self, query: str, *, session_id: str = "", limit: int = 8) -> list[dict]:
        from .memory_hub import MemoryHub
        query = (query or "").strip()
        if not query:
            return []
        rows = MemoryHub(self.path).search(
            query, namespaces=("context",), session_id=session_id, limit=limit)
        return [{"memory_id": f"mem_{row.id}", "session_id": row.session_id,
                 "kind": row.kind, "key": row.key, "value": row.value,
                 "meta": dict(row.meta), "score": row.score,
                 "created_at": row.created_at, "updated_at": row.updated_at}
                for row in rows]

    # -- audit -----------------------------------------------------------
    def audit(self, actor: str, action: str, target: str, *, risk: str = "",
              allowed: bool = True, detail: Mapping[str, Any] | None = None) -> None:
        with self._lock, transaction(self._conn):
            self._conn.execute(
                "INSERT INTO audit(ts,actor,action,target,risk,allowed,detail) VALUES(?,?,?,?,?,?,?)",
                (time.time(), actor, action, target, risk, 1 if allowed else 0,
                 json.dumps(redact_value(dict(detail or {})),
                            ensure_ascii=False)),
            )

    def stats(self) -> dict:
        with self._lock:
            counts = {}
            for table in ("devices", "sessions", "events", "intents", "tasks", "memories", "agent_events"):
                counts[table] = self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        return {"path": str(self.path), "counts": counts, "bytes": self.path.stat().st_size
                if self.path.exists() else 0}
