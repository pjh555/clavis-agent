"""Atomic commit unit for the shared interaction SQLite database."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Mapping

from ..sqlite_store import sqlite_connection


class InteractionUnitOfWork:
    """Commit turn, bus event, WAL and optional terminal marker together.

    Application wires all four stores to the same ``aif.sqlite3`` database.
    Keeping their public read APIs separate is useful, but committing through
    independent connections made partial turns visible after a later failure.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self._lock = threading.RLock()

    def commit_turn(self, *, tx_id: str, turn: Mapping[str, Any],
                    loop_state: Mapping[str, Any],
                    terminal_state: Mapping[str, Any] | None = None,
                    terminal_status: str = "done") -> int:
        turn_id = int(turn.get("id") or turn.get("turn_id") or 0)
        if turn_id <= 0:
            raise ValueError("turn id must be positive")
        now = int(time.time())
        encode = lambda value: json.dumps(
            value, ensure_ascii=False, default=str)
        with self._lock, sqlite_connection(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            existed = db.execute(
                "SELECT 1 FROM interaction_turns WHERE turn_id=?",
                (turn_id,)).fetchone() is not None
            db.execute(
                "INSERT OR REPLACE INTO interaction_turns"
                "(turn_id,kind,ts,text,decision,outcome,triage,latency_ms,"
                "dedup_key,duplicate,status) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (turn_id, str(turn.get("kind") or ""),
                 float(turn.get("ts") or 0), str(turn.get("text") or ""),
                 encode(turn.get("decision") or {}),
                 encode(turn.get("outcome") or {}),
                 encode(turn.get("triage") or {}),
                 int(turn.get("latency_ms") or 0),
                 str(turn.get("dedup_key") or ""),
                 1 if turn.get("duplicate") else 0,
                 str(turn.get("status") or "done")))
            event = None
            if not existed:
                event = db.execute(
                    "INSERT INTO interaction_events(topic,kind,payload,ts) "
                    "VALUES('interaction','turn',?,?)", (encode(dict(turn)), now))
            row = db.execute(
                "SELECT COALESCE(MAX(seq),0) FROM wal_entry WHERE tx_id=?",
                (tx_id,)).fetchone()
            sequence = int(row[0] or 0)
            for key, value in (("turn", dict(turn)),
                               ("loop_state", dict(loop_state))):
                sequence += 1
                db.execute(
                    "INSERT INTO wal_entry(tx_id,seq,key,value) VALUES(?,?,?,?)",
                    (tx_id, sequence, key, encode(value)))
            updated = db.execute(
                "UPDATE wal_tx SET status='committed',closed_ts=? WHERE tx_id=?",
                (now, tx_id))
            if updated.rowcount != 1:
                raise RuntimeError(f"missing WAL transaction: {tx_id}")
            if terminal_state is not None:
                terminal_status = str(terminal_status or "done")
                if terminal_status not in ("done", "failed", "cancelled"):
                    raise ValueError(f"invalid terminal status: {terminal_status}")
                existing = db.execute(
                    "SELECT phase FROM turn_checkpoints WHERE turn_id=? "
                    "AND phase IN ('done','failed','cancelled') LIMIT 1",
                    (turn_id,)).fetchone()
                if existing is None:
                    db.execute(
                        "INSERT INTO turn_checkpoints(turn_id,phase,state,ts) "
                        "VALUES(?,?,?,?)",
                        (turn_id, terminal_status,
                         encode(dict(terminal_state)), now))
                elif str(existing[0]) != terminal_status:
                    raise RuntimeError(
                        f"turn {turn_id} is already terminal: {existing[0]}")
            db.commit()
            return int(event.lastrowid or 0) if event is not None else 0

    def complete_deep_turn(self, *, turn_id: int, status: str,
                           result: Mapping[str, Any],
                           loop_state: Mapping[str, Any]) -> bool:
        """Atomically publish a deep result and its terminal checkpoint."""
        turn_id = int(turn_id)
        status = str(status)
        if turn_id <= 0 or status not in ("done", "failed", "cancelled"):
            raise ValueError("invalid deep terminal")
        now = int(time.time())
        encode = lambda value: json.dumps(
            value, ensure_ascii=False, default=str)
        with self._lock, sqlite_connection(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            terminal = db.execute(
                "SELECT phase FROM turn_checkpoints WHERE turn_id=? "
                "AND phase IN ('done','failed','cancelled') LIMIT 1",
                (turn_id,)).fetchone()
            if terminal is not None:
                return False
            row = db.execute(
                "SELECT decision,outcome FROM interaction_turns WHERE turn_id=?",
                (turn_id,)).fetchone()
            if row is None:
                raise RuntimeError(f"missing interaction turn: {turn_id}")
            try:
                decision = json.loads(row[0] or "{}")
                outcome = json.loads(row[1] or "{}")
            except (TypeError, ValueError):
                decision, outcome = {}, {}
            deep_result = dict(result)
            if deep_result.get("decision") and isinstance(deep_result["decision"], Mapping):
                decision = dict(deep_result["decision"])
            outcome = dict(outcome) if isinstance(outcome, dict) else {}
            outcome["deep"] = deep_result
            db.execute(
                "UPDATE interaction_turns SET decision=?,outcome=?,status=? "
                "WHERE turn_id=?",
                (encode(decision), encode(outcome), status, turn_id))
            completion = {"turn_id": turn_id, "status": status,
                          "decision": decision, "outcome": outcome,
                          "error": str(deep_result.get("error") or "")}
            db.execute(
                "INSERT INTO interaction_events(topic,kind,payload,ts) "
                "VALUES('interaction','turn_completed',?,?)",
                (encode(completion), now))
            tx_id = f"turn-{turn_id}-deep"
            db.execute("DELETE FROM wal_entry WHERE tx_id=?", (tx_id,))
            db.execute(
                "INSERT OR REPLACE INTO wal_tx(tx_id,status,created_ts,closed_ts) "
                "VALUES(?,?,?,?)", (tx_id, "pending", now, None))
            for sequence, (key, value) in enumerate((
                    ("turn_completion", completion),
                    ("loop_state", dict(loop_state))), start=1):
                db.execute(
                    "INSERT INTO wal_entry(tx_id,seq,key,value) VALUES(?,?,?,?)",
                    (tx_id, sequence, key, encode(value)))
            db.execute(
                "UPDATE wal_tx SET status='committed',closed_ts=? WHERE tx_id=?",
                (now, tx_id))
            db.execute(
                "INSERT INTO turn_checkpoints(turn_id,phase,state,ts) "
                "VALUES(?,?,?,?)",
                (turn_id, status, encode({
                    "deep": status == "done",
                    "error": str(deep_result.get("error") or "")}), now))
            db.commit()
            return True
