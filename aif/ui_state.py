"""Persistent UI page states and transitions.

A flat screenshot is not a world model.  This module gives the control loop a
stable page key, visit history and transition counts so repeated states and
stale actions are detectable.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .sqlite_store import sqlite_connection

_SPACE = re.compile(r"\s+")


def _norm(value: str) -> str:
    return _SPACE.sub(" ", str(value or "")).strip().casefold()


@dataclass(frozen=True)
class UiState:
    page_key: str
    app: str
    activity: str
    signature: str
    text: str
    visits: int = 1
    first_seen: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    elements: tuple[dict[str, Any], ...] = ()
    graph: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"page_key": self.page_key, "app": self.app,
                "activity": self.activity, "signature": self.signature,
                "text": self.text, "visits": self.visits,
                "first_seen": self.first_seen, "last_seen": self.last_seen,
                "elements": [dict(item) for item in self.elements],
                "graph": dict(self.graph)}


class UiStateStore:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self._ensure()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS ui_states (
                    page_key TEXT PRIMARY KEY,
                    app TEXT NOT NULL DEFAULT '',
                    activity TEXT NOT NULL DEFAULT '',
                    signature TEXT NOT NULL DEFAULT '',
                    text TEXT NOT NULL DEFAULT '',
                    visits INTEGER NOT NULL DEFAULT 1,
                    first_seen REAL NOT NULL,
                    last_seen REAL NOT NULL,
                    elements TEXT NOT NULL DEFAULT '[]',
                    graph TEXT NOT NULL DEFAULT '{}'
                )
            """)
            columns = {row[1] for row in db.execute(
                "PRAGMA table_info(ui_states)")}
            if "elements" not in columns:
                db.execute("ALTER TABLE ui_states ADD COLUMN "
                           "elements TEXT NOT NULL DEFAULT '[]'")
            if "graph" not in columns:
                db.execute("ALTER TABLE ui_states ADD COLUMN "
                           "graph TEXT NOT NULL DEFAULT '{}'")
            db.execute("""
                CREATE TABLE IF NOT EXISTS ui_transitions (
                    from_page TEXT NOT NULL,
                    to_page TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 1,
                    last_seen REAL NOT NULL,
                    PRIMARY KEY(from_page, to_page)
                )
            """)

    def state(self, page_key: str) -> UiState | None:
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute("SELECT * FROM ui_states WHERE page_key=?",
                             (str(page_key),)).fetchone()
        return self._state(row) if row is not None else None

    def update(self, *, page_key: str, app: str, activity: str,
               signature: str, text: str, previous: str = "",
               elements: Iterable[Any] = ()) -> UiState:
        now = time.time()
        serialized, graph = _element_graph(elements)
        with sqlite_connection(self.path) as db:
            db.execute(
                "INSERT INTO ui_states(page_key,app,activity,signature,text,"
                "visits,first_seen,last_seen,elements,graph) "
                "VALUES(?,?,?,?,?,1,?,?,?,?) "
                "ON CONFLICT(page_key) DO UPDATE SET visits=visits+1, "
                "last_seen=excluded.last_seen, text=excluded.text, "
                "signature=excluded.signature, elements=excluded.elements, "
                "graph=excluded.graph",
                (str(page_key), str(app), str(activity), str(signature),
                 str(text)[:4000], now, now, json.dumps(serialized,
                                                        ensure_ascii=False),
                 json.dumps(graph, ensure_ascii=False)))
            if previous and previous != page_key:
                db.execute(
                    "INSERT INTO ui_transitions(from_page,to_page,count,last_seen) "
                    "VALUES(?,?,1,?) ON CONFLICT(from_page,to_page) DO UPDATE SET "
                    "count=count+1,last_seen=excluded.last_seen",
                    (str(previous), str(page_key), now))
        return self.state(page_key) or UiState(
            str(page_key), str(app), str(activity), str(signature),
            str(text), 1, now, now, tuple(serialized), graph)

    def transitions(self, page_key: str = "", limit: int = 50) -> list[dict]:
        with sqlite_connection(self.path, rows=True) as db:
            if page_key:
                rows = db.execute(
                    "SELECT * FROM ui_transitions WHERE from_page=? "
                    "ORDER BY count DESC LIMIT ?", (str(page_key), int(limit))).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM ui_transitions ORDER BY last_seen DESC LIMIT ?",
                    (int(limit),)).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _state(row) -> UiState:
        return UiState(
            page_key=str(row["page_key"]), app=str(row["app"]),
            activity=str(row["activity"]), signature=str(row["signature"]),
            text=str(row["text"]), visits=int(row["visits"] or 1),
            first_seen=float(row["first_seen"] or 0),
            last_seen=float(row["last_seen"] or 0),
            elements=tuple(_json(row["elements"], [])),
            graph=dict(_json(row["graph"], {})))


class UiStateTracker:
    def __init__(self, *, store: UiStateStore | None = None,
                 history_limit: int = 32):
        self.store = store
        self.history: list[UiState] = []
        self.history_limit = max(2, int(history_limit))
        self.current: UiState | None = None

    @staticmethod
    def page_key(*, app: str, activity: str, text: str,
                 elements: Iterable[Any] = ()) -> tuple[str, str]:
        keys = []
        for element in elements or ():
            value = getattr(element, "stable_key", "") or getattr(element, "text", "")
            if value:
                keys.append(_norm(value))
        signature = _norm(text + " " + " ".join(sorted(keys)))[:2000]
        digest = hashlib.sha1(
            f"{_norm(app)}|{_norm(activity)}|{signature}".encode("utf-8")).hexdigest()
        return "page_" + digest[:20], signature

    def observe(self, *, app: str, activity: str, text: str,
                elements: Iterable[Any] = ()) -> UiState:
        page_key, signature = self.page_key(
            app=app, activity=activity, text=text, elements=elements)
        previous = self.current.page_key if self.current else ""
        state = None
        if self.store is not None:
            try:
                state = self.store.update(
                    page_key=page_key, app=app, activity=activity,
                    signature=signature, text=text, previous=previous,
                    elements=elements)
            except Exception:
                state = None
        if state is None:
            serialized, graph = _element_graph(elements)
            state = UiState(page_key, str(app), str(activity), signature,
                            str(text), elements=tuple(serialized), graph=graph)
        if self.current is None or self.current.page_key != page_key:
            self.history.append(state)
            self.history = self.history[-self.history_limit:]
        self.current = state
        return state

    def transitioned(self) -> bool:
        return len(self.history) >= 2 and (
            self.history[-1].page_key != self.history[-2].page_key)

    def snapshot(self) -> dict:
        return {"current": self.current.as_dict() if self.current else None,
                "history": [item.as_dict() for item in self.history[-8:]],
                "transitions": self.store.transitions(limit=8).__len__()
                if self.store is not None else 0}


def _json(value: str, default: Any) -> Any:
    try:
        parsed = json.loads(value or "")
    except (TypeError, ValueError):
        return default
    return parsed if isinstance(parsed, type(default)) else default


def _element_graph(elements: Iterable[Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Serialize elements and infer parent/child containment from bounds."""
    items = []
    for element in list(elements)[:120]:
        bounds = tuple(getattr(element, "bounds", ()) or ())
        center = tuple(getattr(element, "center", ()) or ())
        if len(bounds) != 4 or len(center) != 2:
            continue
        items.append({
            "key": str(getattr(element, "stable_key", "") or
                       getattr(element, "id", "")),
            "text": str(getattr(element, "text", ""))[:200],
            "role": str(getattr(element, "role", ""))[:40],
            "bounds": [int(value) for value in bounds],
            "center": [int(value) for value in center],
            "depth": int(getattr(element, "depth", 0) or 0),
            "source": str(getattr(element, "source", "")),
        })
    for item in items:
        parent = None
        x, y, w, h = item["bounds"]
        area = max(1, w * h)
        for other in items:
            if other is item:
                continue
            ox, oy, ow, oh = other["bounds"]
            if (ox <= x and oy <= y and ox + ow >= x + w and oy + oh >= y + h
                    and ow * oh > area):
                if parent is None or ow * oh < parent[0]:
                    parent = (ow * oh, other["key"])
        item["parent"] = parent[1] if parent else ""
    children = {}
    for item in items:
        if item["parent"]:
            children.setdefault(item["parent"], []).append(item["key"])
    return items, {"children": children,
                   "roots": [item["key"] for item in items if not item["parent"]]}
