"""Durable operation journal for capability side effects.

The interaction UoW can commit local turn state atomically, but a shell command,
a clipboard write or an Android tap is outside SQLite.  This journal records the
intent *before* the effect and the terminal outcome *after* it, keyed by a stable
operation id supplied by the caller.

Guarantees:

* a completed operation is never re-executed while its row exists (replay);
* an interrupted ``pending`` operation was never started and may be retried;
* an interrupted ``running`` operation is *uncertain* and is not retried
  automatically, because the side effect may already have happened;
* the same operation id with different arguments is rejected.

This is at-most-once replay, not distributed exactly-once.  Real exactly-once
still requires the target system to honour the operation id.
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .sqlite_store import sqlite_connection
from .redact import redact_text, redact_value

DONE = "done"
PENDING = "pending"
CLAIMED = "claimed"
RUNNING = "running"
FAILED = "failed"
UNCERTAIN = "uncertain"

# A claim only covers the gap between intent and handler start (microseconds
# in normal operation). A short lease lets a restarted process reclaim a
# crashed claim without waiting for an operator.
CLAIM_LEASE_SECONDS = 30


@dataclass(frozen=True)
class Operation:
    operation_id: str
    status: str
    attempts: int = 0
    output: Any = None
    error: str = ""
    arguments_hash: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


class OperationJournal:
    """SQLite-backed outbox for side-effecting capability calls."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS capability_operations (
                    operation_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    capability TEXT NOT NULL,
                    arguments_hash TEXT NOT NULL DEFAULT '',
                    arguments TEXT NOT NULL DEFAULT '{}',
                    trace_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    output TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_ts INTEGER NOT NULL,
                    started_ts INTEGER NOT NULL DEFAULT 0,
                    finished_ts INTEGER NOT NULL DEFAULT 0,
                    claim_token TEXT NOT NULL DEFAULT '',
                    claim_origin TEXT NOT NULL DEFAULT 'pending'
                )
            """)
            columns = {row[1] for row in db.execute(
                "PRAGMA table_info(capability_operations)")}
            if "claim_token" not in columns:
                db.execute("ALTER TABLE capability_operations "
                           "ADD COLUMN claim_token TEXT NOT NULL DEFAULT ''")
            if "claim_origin" not in columns:
                db.execute("ALTER TABLE capability_operations "
                           "ADD COLUMN claim_origin TEXT NOT NULL DEFAULT 'pending'")
            db.execute("CREATE INDEX IF NOT EXISTS idx_operations_status "
                       "ON capability_operations(status, created_ts)")
            columns = {str(row[1]) for row in
                       db.execute("PRAGMA table_info(capability_operations)")}
            if "trace_id" not in columns:
                db.execute("ALTER TABLE capability_operations "
                           "ADD COLUMN trace_id TEXT NOT NULL DEFAULT ''")

    @staticmethod
    def arguments_hash(arguments: Mapping[str, Any]) -> str:
        import hashlib
        payload = json.dumps(dict(arguments), ensure_ascii=False,
                             sort_keys=True, default=str)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def begin(self, *, operation_id: str, capability: str,
              arguments: Mapping[str, Any], arguments_hash: str = "",
              task_id: str = "", session_id: str = "",
              trace_id: str = "") -> Operation:
        """Record intent, returning the current state for this operation id."""
        operation_id = str(operation_id or "")
        if not operation_id:
            raise ValueError("operation id is required")
        now = int(time.time())
        encoded = json.dumps(redact_value(dict(arguments)), ensure_ascii=False,
                             default=str)
        digest = arguments_hash or self.arguments_hash(arguments)
        with sqlite_connection(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT status,attempts,output,error,arguments_hash,capability,"
                "task_id,session_id,started_ts,claim_origin "
                "FROM capability_operations WHERE operation_id=?",
                (operation_id,)).fetchone()
            if row is None:
                db.execute(
                    "INSERT INTO capability_operations"
                    "(operation_id,task_id,session_id,capability,arguments_hash,"
                    "arguments,trace_id,status,attempts,created_ts) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (operation_id, str(task_id or ""), str(session_id or ""),
                     str(capability or ""), digest, encoded, str(trace_id or ""),
                     PENDING, 0, now))
                db.commit()
                return Operation(operation_id, PENDING, attempts=0,
                                 arguments_hash=digest)
            status, attempts, output, error, stored_hash = (
                str(row[0]), int(row[1] or 0), str(row[2] or ""),
                str(row[3] or ""), str(row[4] or ""))
            if (stored_hash != digest
                    or tuple(row[5:8]) != (capability, task_id, session_id)):
                return Operation(operation_id, "conflict", attempts=attempts,
                                 error="operation id reused with a different operation scope",
                                 arguments_hash=stored_hash)
            if status == CLAIMED:
                claimed_at = int(row[8] or 0)
                if now - claimed_at >= CLAIM_LEASE_SECONDS:
                    origin = row[9]
                    db.execute(
                        "UPDATE capability_operations SET status=?,claim_token='' "
                        "WHERE operation_id=?", (origin, operation_id))
                    db.commit()
                    return Operation(operation_id, origin, attempts=attempts,
                                     output=_decode(output), error=error,
                                     arguments_hash=stored_hash)
            db.commit()
            return Operation(operation_id, status, attempts=attempts,
                             output=_decode(output), error=error,
                             arguments_hash=stored_hash)

    def claim(self, operation_id: str, *, retry_failed: bool = False) -> str | None:
        """Reserve one executor for this operation id (crash-safe lease)."""
        now = int(time.time())
        token = uuid.uuid4().hex
        with sqlite_connection(self.path) as db:
            cursor = db.execute(
                "UPDATE capability_operations SET status=?,started_ts=?,claim_token=?,"
                "claim_origin=CASE WHEN status=? THEN claim_origin ELSE status END,"
                "attempts=attempts+1 WHERE operation_id=? AND "
                "(status=? OR (? AND status=?) OR (status=? AND started_ts<=? "
                "AND (claim_origin=? OR (? AND claim_origin=?))))",
                (CLAIMED, now, token, CLAIMED, str(operation_id), PENDING,
                 retry_failed, FAILED, CLAIMED, now - CLAIM_LEASE_SECONDS,
                 PENDING, retry_failed, FAILED))
            return token if cursor.rowcount == 1 else None

    def mark_running(self, operation_id: str, token: str, *, running_task: str = "") -> bool:
        """Mark the handler as actually invoked (the uncertain boundary)."""
        now = int(time.time())
        guard = (" AND task_id=? AND EXISTS "
                 "(SELECT 1 FROM tasks WHERE task_id=? AND status='running')"
                 if running_task else "")
        task_args = (running_task, running_task) if running_task else ()
        with sqlite_connection(self.path) as db:
            cursor = db.execute(
                "UPDATE capability_operations SET status=?,started_ts=? "
                "WHERE operation_id=? AND claim_token=? AND status=? AND started_ts>?" + guard,
                (RUNNING, now, str(operation_id), token, CLAIMED,
                 now - CLAIM_LEASE_SECONDS, *task_args))
            return cursor.rowcount == 1

    def release(self, operation_id: str, token: str) -> bool:
        """Release an attempt that was never invoked."""
        with sqlite_connection(self.path) as db:
            cursor = db.execute(
                "UPDATE capability_operations SET status=claim_origin,claim_token='' "
                "WHERE operation_id=? AND claim_token=? AND status=?",
                (str(operation_id), token, CLAIMED))
            return cursor.rowcount == 1

    def defer_preflight(self, operation_id: str, token: str) -> bool:
        """Release a running attempt whose adapter declined before any mutation."""
        with sqlite_connection(self.path) as db:
            updated = db.execute(
                "UPDATE capability_operations SET status=claim_origin,claim_token='' "
                "WHERE operation_id=? AND claim_token=? AND status=?",
                (str(operation_id), token, RUNNING))
            return updated.rowcount == 1

    def finish(self, *, operation_id: str, token: str, ok: bool,
               output: Any = None, error: str = "", uncertain: bool = False) -> bool:
        status = UNCERTAIN if uncertain else DONE if ok else FAILED
        encoded = json.dumps(redact_value(output), ensure_ascii=False,
                             default=str)
        with sqlite_connection(self.path) as db:
            cursor = db.execute(
                "UPDATE capability_operations SET status=?,output=?,error=?,"
                "finished_ts=?,claim_token='' "
                "WHERE operation_id=? AND claim_token=? AND status=?",
                (status, encoded, redact_text(error), int(time.time()),
                 str(operation_id), token, RUNNING))
            return cursor.rowcount == 1

    def reconcile_stale(self, *, running_timeout: float = 300.0,
                        claimed_timeout: float = CLAIM_LEASE_SECONDS) -> dict:
        """Expire stale leases without replaying uncertain side effects.

        A running operation older than ``running_timeout`` is marked uncertain
        because its side effect may already have happened.  A stale claim never
        reached the handler and is released back to its origin so it can retry.
        """
        now = int(time.time())
        with sqlite_connection(self.path) as db:
            running = db.execute(
                "UPDATE capability_operations SET status=?,claim_token='',"
                "finished_ts=?,error=CASE WHEN error='' THEN ? ELSE error END "
                "WHERE status=? AND started_ts>0 AND started_ts<=?",
                (UNCERTAIN, now, "stale running operation: outcome unknown",
                 RUNNING, now - max(1.0, float(running_timeout)))).rowcount
            claimed = db.execute(
                "UPDATE capability_operations SET status=claim_origin,"
                "claim_token='' WHERE status=? AND started_ts<=?",
                (CLAIMED, now - max(1.0, float(claimed_timeout)))).rowcount
            # Pending/claimed rows whose owner task is already cancelled,
            # failed or missing can never legitimately start.  Close them so a
            # cancelled task does not leave permanent resource blockers.
            tables = {str(row[0]) for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            abandoned = 0
            if "tasks" in tables:
                abandoned = db.execute(
                    "UPDATE capability_operations SET status=?,claim_token='',"
                    "finished_ts=?,error=? WHERE status IN (?,?) AND task_id!='' "
                    "AND NOT EXISTS (SELECT 1 FROM tasks WHERE "
                    "tasks.task_id=capability_operations.task_id AND tasks.status "
                    "IN ('running','paused','waiting_confirmation'))",
                    (FAILED, now, "owner task is no longer runnable",
                     PENDING, CLAIMED)).rowcount
        return {"running_uncertain": max(0, running),
                "claims_released": max(0, claimed),
                "pending_abandoned": max(0, abandoned)}

    def get(self, operation_id: str) -> Operation | None:
        with sqlite_connection(self.path, rows=True) as db:
            row = db.execute(
                "SELECT * FROM capability_operations WHERE operation_id=?",
                (str(operation_id),)).fetchone()
        if row is None:
            return None
        return Operation(
            operation_id=str(row["operation_id"]), status=str(row["status"]),
            attempts=int(row["attempts"] or 0), output=_decode(row["output"]),
            error=str(row["error"] or ""),
            arguments_hash=str(row["arguments_hash"] or ""),
            meta={"task_id": row["task_id"], "session_id": row["session_id"],
                  "capability": row["capability"],
                  "trace_id": row["trace_id"] if "trace_id" in row.keys() else "",
                  "created_ts": row["created_ts"],
                  "started_ts": row["started_ts"],
                  "finished_ts": row["finished_ts"]})

    def stats(self, limit: int = 20) -> dict:
        limit = max(1, min(200, int(limit)))
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT status,COUNT(*) AS n FROM capability_operations "
                "GROUP BY status").fetchall()
            counts = {str(row["status"]): int(row["n"]) for row in rows}
            recent = db.execute(
                "SELECT operation_id,capability,status,attempts,error,created_ts,trace_id "
                "FROM capability_operations WHERE status IN (?,?,?,?) "
                "ORDER BY created_ts DESC LIMIT ?",
                (PENDING, CLAIMED, RUNNING, UNCERTAIN, limit)).fetchall()
        return {
            "counts": counts,
            "total": sum(counts.values()),
            "uncertain": counts.get(RUNNING, 0) + counts.get(UNCERTAIN, 0),
            "claimed": counts.get(CLAIMED, 0),
            "pending": counts.get(PENDING, 0),
            "recent": [dict(row) for row in recent],
        }

    def prune(self, *, keep_days: int = 30) -> int:
        """Drop old standalone receipts while preserving task recovery evidence."""
        cutoff = int(time.time()) - max(1, int(keep_days)) * 86400
        with sqlite_connection(self.path) as db:
            cursor = db.execute(
                "DELETE FROM capability_operations WHERE status IN (?,?) "
                "AND task_id='' AND finished_ts>0 AND finished_ts<?",
                (DONE, FAILED, cutoff))
            return int(cursor.rowcount or 0)


def _decode(raw: Any) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw
