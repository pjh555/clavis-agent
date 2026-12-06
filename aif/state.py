"""State schema versioning and conservative file retention helpers."""
from __future__ import annotations

import shutil
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Sequence

from .sqlite_store import sqlite_connection


@dataclass(frozen=True)
class Migration:
    version: int
    apply: Callable[[sqlite3.Connection], None]


class SchemaMigrator:
    """Idempotent, ordered SQLite migrations with a pre-change backup."""

    def __init__(self, path: str | Path, component: str,
                 migrations: Sequence[Migration], *, backup: bool = True):
        self.path = Path(path).expanduser()
        self.component = str(component)
        self.migrations = sorted(migrations, key=lambda item: item.version)
        self.backup = backup

    def current(self) -> int:
        with sqlite_connection(self.path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS schema_version ("
                       "component TEXT PRIMARY KEY,version INTEGER NOT NULL,"
                       "applied_at INTEGER NOT NULL)")
            row = db.execute("SELECT version FROM schema_version WHERE component=?",
                             (self.component,)).fetchone()
            return int(row[0]) if row else 0

    def ensure(self) -> dict:
        applied = []
        self.path.parent.mkdir(parents=True, exist_ok=True)
        version = self.current()
        pending = [item for item in self.migrations if item.version > version]
        if not pending:
            return {"component": self.component, "from": version,
                    "to": version, "applied": [], "backup": ""}
        backup_path = ""
        if self.backup and self.path.exists():
            backup_path = str(self.path) + f".bak.{int(time.time())}"
            shutil.copy2(self.path, backup_path)
        for migration in pending:
            with sqlite_connection(self.path) as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    migration.apply(db)
                    db.execute(
                        "INSERT OR REPLACE INTO schema_version"
                        "(component,version,applied_at) VALUES(?,?,?)",
                        (self.component, migration.version, int(time.time())))
                    db.commit()
                except Exception:
                    db.rollback()
                    raise
            applied.append(migration.version)
        return {"component": self.component, "from": version,
                "to": applied[-1] if applied else version,
                "applied": applied, "backup": backup_path}


@dataclass(frozen=True)
class RetentionCandidate:
    path: Path
    bytes: int
    mtime: float

    def as_dict(self) -> dict:
        return {"path": str(self.path), "bytes": self.bytes,
                "mtime": self.mtime}


class FileRetention:
    """Select old files; deletion is always explicit."""

    def __init__(self, root: str | Path, *, keep_days: int = 30):
        self.root = Path(root).expanduser()
        self.keep_days = max(1, int(keep_days))

    def plan(self) -> list[RetentionCandidate]:
        cutoff = time.time() - self.keep_days * 86400
        result = []
        for path in sorted(self.root.rglob("*")):
            try:
                stat = path.stat()
            except OSError:
                continue
            if not path.is_file() or stat.st_mtime >= cutoff:
                continue
            # Never let generic file retention delete the state databases.
            if path.suffix in (".sqlite3", ".db", ".db-wal", ".db-shm"):
                continue
            result.append(RetentionCandidate(path, stat.st_size, stat.st_mtime))
        return result

    def apply(self, candidates: Iterable[RetentionCandidate] | None = None) -> dict:
        selected = list(candidates if candidates is not None else self.plan())
        freed = 0
        removed = 0
        for item in selected:
            try:
                item.path.unlink()
                removed += 1
                freed += item.bytes
            except OSError:
                continue
        return {"removed": removed, "freed_bytes": freed,
                "candidates": len(selected)}


def baseline_database(path: str | Path, component: str) -> dict:
    """Record the current schema as version 1 without altering tables."""
    migrator = SchemaMigrator(path, component, [Migration(1, lambda db: None)])
    return migrator.ensure()
