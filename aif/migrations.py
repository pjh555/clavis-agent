"""Concrete table-level migrations for terminal-owned databases."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from .state import Migration, SchemaMigrator
from .memory_hub import MemoryHub


def _create_operations(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS capability_operations (
            operation_id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL DEFAULT '',
            session_id TEXT NOT NULL DEFAULT '',
            capability TEXT NOT NULL,
            arguments_hash TEXT NOT NULL DEFAULT '',
            arguments TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            output TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            created_ts INTEGER NOT NULL,
            started_ts INTEGER NOT NULL DEFAULT 0,
            finished_ts INTEGER NOT NULL DEFAULT 0
        )
    """)


def _add_operation_trace(db: sqlite3.Connection) -> None:
    columns = {str(row[1]) for row in
               db.execute("PRAGMA table_info(capability_operations)")}
    if "trace_id" not in columns:
        db.execute("ALTER TABLE capability_operations "
                   "ADD COLUMN trace_id TEXT NOT NULL DEFAULT ''")


def _create_trace_events(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS trace_events (
            trace_id TEXT NOT NULL,
            span_id TEXT NOT NULL,
            parent_id TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL,
            name TEXT NOT NULL,
            start_ts REAL NOT NULL,
            end_ts REAL NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'running',
            attrs TEXT NOT NULL DEFAULT '{}'
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_trace_events_trace "
               "ON trace_events(trace_id, start_ts)")


def _create_activity(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS activity (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts INTEGER NOT NULL,
            kind TEXT NOT NULL DEFAULT 'app',
            app_id TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT 'other',
            url TEXT NOT NULL DEFAULT '',
            media_title TEXT NOT NULL DEFAULT '',
            media_artist TEXT NOT NULL DEFAULT ''
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_activity_ts ON activity(ts)")


def _add_activity_album(db: sqlite3.Connection) -> None:
    columns = {str(row[1]) for row in db.execute("PRAGMA table_info(activity)")}
    if "media_album" not in columns:
        db.execute("ALTER TABLE activity ADD COLUMN media_album TEXT NOT NULL DEFAULT ''")


def _add_knowledge_tags(db: sqlite3.Connection) -> None:
    columns = {str(row[1]) for row in db.execute("PRAGMA table_info(facts)")}
    if "tags" not in columns:
        db.execute("ALTER TABLE facts ADD COLUMN tags TEXT NOT NULL DEFAULT '[]'")


def _create_knowledge(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS facts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            domain TEXT NOT NULL DEFAULT 'general',
            value TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'chat',
            confidence REAL NOT NULL DEFAULT 0.7,
            created_ts INTEGER NOT NULL,
            updated_ts INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS recommendation_log (
            id TEXT PRIMARY KEY,
            created_ts INTEGER NOT NULL,
            domain TEXT NOT NULL DEFAULT 'general',
            type TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '',
            goal TEXT NOT NULL DEFAULT '',
            score REAL NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'shown'
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recommendation_id TEXT NOT NULL DEFAULT '',
            domain TEXT NOT NULL DEFAULT 'general',
            value TEXT NOT NULL DEFAULT '',
            action TEXT NOT NULL DEFAULT '',
            created_ts INTEGER NOT NULL
        )
    """)


def _merge_legacy_memory(root: Path) -> dict:
    """Copy old per-feature memory DBs into the unified aif.sqlite3 hub."""
    target_path = root / "aif.sqlite3"
    if not target_path.is_file():
        return {"component": "memory", "applied": False, "copied": 0}
    sources = (
        (root / "plan_memory.sqlite3", ("plan",)),
        (root / "knowledge.sqlite3", ("knowledge",)),
        (root / "memory.sqlite3", ("core", "archival", "episodic")),
        (root / "proactive" / "memory.sqlite3",
         ("core", "archival", "episodic")),
    )
    target = MemoryHub(target_path)
    copied = 0
    for path, namespaces in sources:
        if not path.is_file():
            continue
        try:
            source = MemoryHub(path)
        except Exception:
            continue
        for namespace in namespaces:
            for record in source.search("", namespaces=(namespace,),
                                        limit=100000):
                target.put(
                    record.namespace, record.kind, record.key, record.value,
                    session_id=record.session_id,
                    source=(record.source or "legacy"),
                    confidence=record.confidence, meta=record.meta)
                copied += 1
    return {"component": "memory", "applied": copied > 0,
            "copied": copied}


def run_state_migrations(state_dir: str | Path) -> list[dict]:
    """Apply known component migrations; safe to call on every startup."""
    root = Path(state_dir).expanduser()
    aif = root / "aif.sqlite3"
    results = []
    if aif.is_file():
        results.append(SchemaMigrator(aif, "operations", [
            Migration(1, _create_operations),
            Migration(2, _add_operation_trace),
        ], backup=True).ensure())
        results.append(SchemaMigrator(aif, "traces", [
            Migration(1, _create_trace_events),
        ], backup=False).ensure())
        results.append(SchemaMigrator(aif, "aif", [
            Migration(1, lambda db: None),
        ], backup=False).ensure())
    activity = root / "activity.sqlite3"
    if activity.is_file():
        results.append(SchemaMigrator(activity, "activity", [
            Migration(1, _create_activity),
            Migration(2, _add_activity_album),
        ], backup=True).ensure())
    knowledge = root / "knowledge.sqlite3"
    if knowledge.is_file():
        results.append(SchemaMigrator(knowledge, "knowledge", [
            Migration(1, _create_knowledge),
            Migration(2, _add_knowledge_tags),
        ], backup=True).ensure())
    results.append(_merge_legacy_memory(root))
    return results
