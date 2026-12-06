"""Single interaction runtime — one entry point, one timeline, one snapshot.

Architectural problems this solves (see docs/architecture-v3.md):
- many HTTP entry points (/v1/companion/*, /v1/loop/*, /v1/activity/*, ...)
  each re-implementing orchestration -> one `handle(event)` API;
- state split across companion-state.json, loop-state.json, verified ledger
  and knowledge DB -> one snapshot with a turn history;
- QML polling six services on independent timers -> one snapshot endpoint;
- terminal adapter (agentd) holding business logic -> ports are injected here,
  the adapter only translates HTTP/QML into typed events.

The runtime wraps the OODA loop (aif.proactive) as its execution core and adds
turn identity, an event queue, subscribers and a durable turn log.
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..observability import Metrics
from ..trace import trace_scope
from ..memory_tiers import TieredMemory
from ..memory_vectors import EmbeddingPort
from ..observability import PERSISTENCE
from ..aip.transport import AipTransport, InProcessTransport
from ..proactive.conversation import from_outcome
from ..proactive.commands import ACTION_TTL, public_commands
from .bus import DurableEventBus
from .graph import END
from .wal import WriteAheadLog
from .checkpoint import TurnCheckpointer
from .turns import has_public_outcome


@dataclass
class InteractionEvent:
    kind: str  # tick | wake | voice | click | window | user
    payload: dict[str, Any] = field(default_factory=dict)
    ts: float = 0.0

    @staticmethod
    def parse(value: dict | None, *, now: float | None = None) -> "InteractionEvent":
        value = value if isinstance(value, dict) else {}
        return InteractionEvent(
            kind=str(value.get("kind") or value.get("source") or "tick"),
            payload=dict(value.get("payload") or value),
            ts=float(value.get("ts") or (now if now is not None else time.time())))


@dataclass
class Turn:
    id: int
    kind: str
    ts: float
    text: str = ""
    decision: dict[str, Any] = field(default_factory=dict)
    outcome: dict[str, Any] = field(default_factory=dict)
    triage: dict[str, Any] = field(default_factory=dict)
    latency_ms: int = 0
    dedup_key: str = ""
    duplicate: bool = False
    status: str = "done"  # pending | done | failed | cancelled

    def as_dict(self) -> dict:
        return {"id": self.id, "kind": self.kind, "ts": self.ts, "text": self.text,
                "decision": self.decision, "outcome": self.outcome,
                "triage": self.triage, "latency_ms": self.latency_ms,
                "dedup_key": self.dedup_key, "duplicate": self.duplicate,
                "status": self.status}


class _TurnCommit(threading.Event):
    """Signal the initial commit's outcome to the loop."""

    committed = False


class InteractionRuntime:
    def __init__(self, loop: Any, *, state_dir: str | Path | None = None,
                 clock=time.time, history_limit: int = 24,
                 memory: TieredMemory | None = None,
                 checkpointer: TurnCheckpointer | None = None,
                 bus: DurableEventBus | None = None,
                 wal: WriteAheadLog | None = None,
                 embedder: EmbeddingPort | None = None,
                 transport: AipTransport | None = None,
                 turn_store: Any | None = None,
                 unit_of_work: Any | None = None,
                 command_validator: Callable[[dict], bool] | None = None):
        self.loop = loop
        self.transport = transport or InProcessTransport(self.handle)
        self.turn_store = turn_store
        self.unit_of_work = unit_of_work
        self.command_validator = command_validator
        self._last_spoken: dict[str, Any] = {}
        self._closed = False
        self.clock = clock
        self.history_limit = history_limit
        self.memory = memory or (TieredMemory(Path(state_dir) / "aif.sqlite3",
                                              embedder=embedder) if state_dir else None)
        self.checkpointer = checkpointer or (TurnCheckpointer(Path(state_dir) / "turns.sqlite3")
                                             if state_dir else None)
        self.bus = bus or (DurableEventBus(Path(state_dir) / "events.sqlite3")
                           if state_dir else None)
        self.wal = wal or (WriteAheadLog(Path(state_dir) / "wal.sqlite3")
                           if state_dir else None)
        self.wal_state: dict[str, Any] = {}
        if self.wal:
            self.wal_recovery = self.wal.recover(lambda state: self.wal_state.update(state))
        else:
            self.wal_recovery = {"rolled_forward": 0, "rolled_back": 0}
        recovered_loop_state = self.wal_state.get("loop_state")
        restore_state = getattr(self.loop, "restore_state", None)
        if isinstance(recovered_loop_state, dict) and callable(restore_state):
            try:
                restore_state(recovered_loop_state)
            except Exception as error:
                PERSISTENCE.record("interaction_wal_restore", error)
        self._lock = threading.RLock()
        # Serializes turn execution so WAL/checkpoint ids and loop state cannot
        # interleave between concurrent HTTP requests.
        self._exec_lock = threading.RLock()
        self.metrics = Metrics()
        self._turns: list[Turn] = []
        self._next_id = 1
        self._last_turn_id = 0
        self._subscribers: list[Callable[[Turn], None]] = []
        self.state_path = Path(state_dir).expanduser() / "interaction-turns.json" if state_dir else None
        self._load()
        if self.checkpointer is not None:
            try:
                self._next_id = max(self._next_id, self.checkpointer.next_id())
            except Exception as error:
                PERSISTENCE.record("interaction_checkpoint_watermark", error)

    def _load(self) -> None:
        if self.turn_store is not None:
            try:
                rows = self.turn_store.recent(self.history_limit)
            except Exception as error:
                PERSISTENCE.record("interaction_load", error)
                rows = []
            if rows:
                for item in rows:
                    self._turns.append(Turn(
                        id=int(item.get("id") or 0),
                        kind=str(item.get("kind") or "tick"),
                        ts=float(item.get("ts") or 0),
                        text=str(item.get("text") or ""),
                        decision=item.get("decision") or {},
                        outcome=item.get("outcome") or {},
                        triage=item.get("triage") or {},
                        latency_ms=int(item.get("latency_ms") or 0),
                        dedup_key=str(item.get("dedup_key") or ""),
                        duplicate=bool(item.get("duplicate")),
                        status=str(item.get("status") or "done")))
                self._next_id = self.turn_store.next_id()
                self._last_turn_id = max((turn.id for turn in self._turns), default=0)
                try:
                    self._last_spoken = self.turn_store.last_interaction() or {}
                except Exception as error:
                    PERSISTENCE.record("interaction_last_spoken", error)
                return
            # First run after migration: import the legacy JSON once.
        if not self.state_path or not self.state_path.is_file():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            for item in data.get("turns", [])[-self.history_limit:]:
                self._turns.append(Turn(
                    id=int(item.get("id") or 0), kind=str(item.get("kind") or "tick"),
                    ts=float(item.get("ts") or 0), decision=item.get("decision") or {},
                    outcome=item.get("outcome") or {}, triage=item.get("triage") or {},
                    latency_ms=int(item.get("latency_ms") or 0),
                    status=str(item.get("status") or "done")))
            self._next_id = int(data.get("next_id") or (len(self._turns) + 1))
        except (OSError, ValueError, TypeError):
            pass
        self._last_turn_id = max((turn.id for turn in self._turns), default=0)
        if not self._last_spoken:
            for turn in reversed(self._turns):
                if has_public_outcome(turn.outcome):
                    self._last_spoken = turn.as_dict()
                    break
        if self.turn_store is not None and self._turns:
            try:
                self.turn_store.upsert(turn.as_dict() for turn in self._turns)
            except Exception as error:
                PERSISTENCE.record("interaction_migrate", error)

    def _save(self, *, strict: bool = False) -> None:
        if self.turn_store is not None:
            try:
                self.turn_store.upsert(
                    turn.as_dict() for turn in self._turns[-self.history_limit:])
            except Exception as error:
                PERSISTENCE.record("interaction_save", error)
                if strict:
                    raise
            return
        if not self.state_path:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            payload = {"next_id": self._next_id,
                       "turns": [turn.as_dict() for turn in self._turns[-self.history_limit:]]}
        self.state_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def _publish_turn(self, turn: Turn) -> None:
        """Update the visible projection without changing the order of turn IDs."""
        turns = [item for item in self._turns if item.id != turn.id]
        turns.append(turn)
        self._turns = sorted(turns, key=lambda item: item.id)[-self.history_limit:]
        self._last_turn_id = max(self._last_turn_id, turn.id)
        if (has_public_outcome(turn.outcome)
                and turn.id >= int(self._last_spoken.get("id") or 0)):
            self._last_spoken = turn.as_dict()

    def send(self, command: dict[str, Any]) -> dict[str, Any]:
        """Send an AIP command through the configured transport."""
        return self.transport.send(dict(command))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        close = getattr(self.transport, "close", None)
        if callable(close):
            close()
        close = getattr(self.turn_store, "close", None)
        if callable(close):
            close()

    def subscribe(self, callback: Callable[[Turn], None]) -> None:
        with self._lock:
            self._subscribers.append(callback)

    def unsubscribe(self, callback: Callable[[Turn], None]) -> None:
        with self._lock:
            self._subscribers = [item for item in self._subscribers if item is not callback]

    def handle(self, event: dict | None) -> dict:
        """Serialize interaction events so turn ids and WAL cannot interleave."""
        if isinstance(event, dict) and (event.get("kind") or event.get("source")) == "companion_selection":
            return {"ok": False, "error": "use the selection observer"}
        with trace_scope(), self._exec_lock:
            return self._handle_locked(event)

    def record_companion_selection(self, commands: list[dict]) -> dict:
        with trace_scope(), self._exec_lock:
            return self._handle_locked({"kind": "companion_selection", "commands": commands})

    def _handle_locked(self, event: dict | None, *,
                       turn_id_override: int = 0,
                       resume_from: str | None = None,
                       resume_state: dict[str, Any] | None = None,
                       skip_fast_speak: bool = False) -> dict:
        parsed = InteractionEvent.parse(event, now=self.clock())
        started = time.perf_counter()
        # Repeated app-open notifications for the same window are noise: the
        # fast path would otherwise speak the same line again. Suppress them
        # before allocating an id or writing any side effect.
        dedup_key = ""
        if parsed.kind == "app_open":
            window = parsed.payload.get("window")
            if isinstance(window, dict):
                app = str(window.get("app_id") or window.get("appId") or "")
                title = str(window.get("title") or "")
                dedup_key = f"app_open|{window.get('id') or 0}|{app}|{title}"
        if parsed.kind == "companion_selection":
            if not isinstance(parsed.payload.get("commands"), list):
                return {"ok": False, "error": "selection evidence unavailable"}
        duplicate = False
        if dedup_key:
            with self._lock:
                previous = next((turn for turn in reversed(self._turns[-8:])
                                 if turn.kind == "app_open"), None)
                duplicate = bool(previous and previous.dedup_key == dedup_key
                                 and previous.status in ("done", "pending")
                                 and 0 <= parsed.ts - previous.ts < 8)
        if duplicate and turn_id_override <= 0:
            with self._lock:
                last_id = self._last_turn_id
            return {"ok": True, "ran": False, "duplicate": True,
                    "kind": parsed.kind, "turn_id": last_id}
        # Allocate the id exactly once, under the state lock, and reuse it for
        # WAL, checkpoint, Turn and every return path.
        with self._lock:
            if turn_id_override > 0:
                turn_id = int(turn_id_override)
                self._next_id = max(self._next_id, turn_id + 1)
            else:
                turn_id = self._next_id
                self._next_id += 1
        tx_id = f"turn-{turn_id}"
        durable_ready = _TurnCommit()
        wal_committed = False
        wal_started = False
        public_committed = False
        projection_before: tuple[list[Turn], int, dict[str, Any]] | None = None
        snapshot_state = getattr(self.loop, "snapshot_state", None)
        loop_state_before = (snapshot_state() if callable(snapshot_state)
                             else getattr(getattr(self.loop, "state", None),
                                          "as_dict", lambda: {})())
        def begin_turn() -> None:
            nonlocal wal_started
            if self.wal:
                self.wal.begin(tx_id)
                wal_started = True
                write_before = getattr(self.wal, "write", None)
                if callable(write_before):
                    write_before(tx_id, "loop_state_before", loop_state_before)
            if self.checkpointer and turn_id_override <= 0:
                event_payload = {key: value for key, value in parsed.payload.items()
                                 if key != "force"}
                # Persist the full payload, not just kind/text, so a resume can
                # reconstruct the window/device context.
                self.checkpointer.save(turn_id, "request", {
                    "event": {"kind": parsed.kind,
                              "text": str(parsed.payload.get("text") or ""),
                              "payload": event_payload, "ts": parsed.ts},
                    "dedup_key": dedup_key})
                self.checkpointer.save(turn_id, "observe", {"kind": parsed.kind})
                self.checkpointer.save(turn_id, "triage", {"kind": parsed.kind})

        try:
            if turn_id_override <= 0:
                begin_turn()
            # _exec_lock already serializes writers; do not hold the state lock
            # during slow OCR/model/fast-speak or snapshot() would block.
            if parsed.kind in ("user", "wake", "voice", "click", "app_open", "companion_selection"):
                extra = {key: value for key, value in parsed.payload.items()
                         if key not in ("text", "force", "checkpointer",
                                        "turn_id", "durable_ready",
                                        "skip_fast_speak", "terminal_sink",
                                        "resume_from", "resume_state")}
                result = self.loop.event(
                    parsed.kind, str(parsed.payload.get("text") or ""),
                    checkpointer=self.checkpointer, turn_id=turn_id,
                    durable_ready=durable_ready,
                    terminal_sink=self._commit_deep_result,
                    resume_from=resume_from, resume_state=resume_state,
                    skip_fast_speak=skip_fast_speak,
                    **extra)
            else:
                result = self.loop.tick(force=bool(parsed.payload.get("force")),
                                        checkpointer=self.checkpointer,
                                        turn_id=turn_id,
                                        durable_ready=durable_ready,
                                        terminal_sink=self._commit_deep_result,
                                        resume_from=resume_from,
                                        resume_state=resume_state,
                                        skip_fast_speak=skip_fast_speak)
            if turn_id_override > 0:
                if result.get("retryable") or result.get("cancelled"):
                    return {**result, "turn_id": turn_id}
                begin_turn()
            result_outcome = dict(result.get("outcome") or {})
            result_decision = dict(result.get("decision") or {})
            if turn_id_override > 0:
                # A resumed turn already published its fast message. Preserve
                # the original outcome/decision while merging the new deep data.
                existing: Any = None
                with self._lock:
                    existing = next((item for item in self._turns
                                     if item.id == turn_id_override), None)
                if existing is None and self.turn_store is not None:
                    getter = getattr(self.turn_store, "get", None)
                    stored = getter(turn_id_override) if callable(getter) else None
                    if isinstance(stored, dict):
                        existing = stored
                if existing is not None:
                    if isinstance(existing, Turn):
                        base_outcome = dict(existing.outcome or {})
                        base_decision = dict(existing.decision or {})
                    else:
                        base_outcome = dict(existing.get("outcome") or {})
                        base_decision = dict(existing.get("decision") or {})
                    base_outcome.update(result_outcome)
                    base_decision.update(result_decision)
                    result_outcome, result_decision = base_outcome, base_decision
            internal = result.get("internal")
            if internal and not has_public_outcome(result_outcome):
                # Internal results are not public turns, so only their WAL
                # transaction participates in the durability barrier.
                if self.wal:
                    self.wal.write(tx_id, "internal", result)
                    self.wal.commit(tx_id)
                    wal_committed = True
                if self.checkpointer:
                    self.checkpointer.complete(turn_id, {"internal": True})
                with self._lock:
                    last_id = self._last_turn_id
                return {"ok": True, "ran": False, "internal": True,
                        "turn_id": last_id}
            deep_pending = bool(
                result.get("pending") and result.get("deep_started"))
            pending = deep_pending or result.get("reconciliation_required") is True
            turn_status = ("pending" if pending else
                           "cancelled" if result.get("cancelled") is True else
                           "failed" if result.get("ok") is False else "done")
            turn = Turn(id=turn_id, kind=parsed.kind, ts=parsed.ts,
                        text=str(parsed.payload.get("text") or ""),
                        decision=result_decision,
                        outcome=result_outcome,
                        triage=result.get("triage") or {},
                        latency_ms=int((time.perf_counter() - started) * 1000),
                        dedup_key=dedup_key, status=turn_status)
            if self.checkpointer and not pending and turn.decision.get("kind") != "act":
                phase = "act" if (turn.decision.get("kind") == "act") else "speak"
                self.checkpointer.save(
                    turn.id, "orient", {"app": (turn.outcome.get("app") or {})})
                self.checkpointer.save(turn.id, "decide", turn.decision)
                self.checkpointer.save(turn.id, phase, turn.outcome)
            # Commit every public durable view before publishing a terminal
            # checkpoint. The sinks are independent SQLite stores, so the
            # checkpoint is the final visibility marker, not an early promise.
            state_snapshot = getattr(self.loop, "snapshot_state", None)
            loop_state = (state_snapshot() if callable(state_snapshot)
                          else getattr(getattr(self.loop, "state", None),
                                       "as_dict", lambda: {})())
            terminal_state = {
                "message": (turn.outcome.get("message") or ""),
                "error": str(result.get("error") or
                             (turn.outcome or {}).get("error") or "")}
            if self.unit_of_work is not None:
                self.unit_of_work.commit_turn(
                    tx_id=tx_id, turn=turn.as_dict(), loop_state=loop_state,
                    terminal_state=None if pending else terminal_state,
                    terminal_status=turn_status)
                wal_committed = True
                public_committed = True
                with self._lock:
                    self._publish_turn(turn)
            else:
                with self._lock:
                    projection_before = (
                        list(self._turns), self._last_turn_id,
                        dict(self._last_spoken))
                    self._publish_turn(turn)
                self._save(strict=True)
                if self.bus:
                    self.bus.publish("turn", turn.as_dict())
                if self.wal:
                    self.wal.write(tx_id, "turn", turn.as_dict())
                    self.wal.write(tx_id, "loop_state", loop_state)
                    self.wal.commit(tx_id)
                    wal_committed = True
                public_committed = True
                if self.checkpointer and not pending:
                    if turn_status == "cancelled":
                        self.checkpointer.cancel(turn.id, terminal_state)
                    elif turn_status == "failed":
                        self.checkpointer.fail(turn.id, terminal_state)
                    else:
                        self.checkpointer.complete(turn.id, terminal_state)
            if self.wal:
                try:
                    self.wal_state.update(self.wal.entries(tx_id))
                except Exception as state_error:
                    PERSISTENCE.record("interaction_wal_state", state_error)
        except Exception as error:
            if self.wal and wal_started and not wal_committed:
                try:
                    self.wal.abort(tx_id)
                except Exception as abort_error:
                    PERSISTENCE.record("interaction_wal_abort", abort_error)
            if self.checkpointer:
                try:
                    phase = getattr(self.checkpointer, "phase", lambda _id: "")(turn_id)
                    may_have_acted = (phase == "fast:act" and
                                      self.checkpointer.last_state(turn_id).get("fast_action") == "entered")
                    if not may_have_acted:
                        self.checkpointer.fail(turn_id, {"error": str(error)})
                except Exception as checkpoint_error:
                    PERSISTENCE.record("interaction_checkpoint_fail", checkpoint_error)
            if not public_committed and projection_before is not None:
                with self._lock:
                    previous_turns, previous_last_id, previous_spoken = projection_before
                    self._turns = previous_turns
                    self._last_turn_id = previous_last_id
                    self._last_spoken = previous_spoken
            restore_state = getattr(self.loop, "restore_state", None)
            if not public_committed and callable(restore_state):
                try:
                    restore_state(loop_state_before)
                except Exception as restore_error:
                    PERSISTENCE.record("interaction_loop_rollback", restore_error)
            raise
        finally:
            durable_ready.committed = public_committed
            durable_ready.set()
        if self.memory:
            try:
                summary = str(turn.outcome.get("message") or turn.kind)[:200]
                self.memory.episode(turn.id, summary)
            except Exception as memory_error:
                PERSISTENCE.record("interaction_memory_episode", memory_error)
        with self._lock:
            subscribers = list(self._subscribers)
        for callback in subscribers:
            try:
                callback(turn)
            except Exception:
                pass
        self.metrics.observe("turn", turn.latency_ms,
                             error=str((result.get("outcome") or {}).get("error") or ""))
        result["turn_id"] = turn.id
        result["latency_ms"] = turn.latency_ms
        return result

    def _commit_deep_result(self, result: Any,
                            loop_state: dict[str, Any]) -> bool:
        """Commit the immutable deep result before the loop publishes it."""
        turn_id = int(getattr(result, "turn_id", 0) or 0)
        status = str(getattr(result, "status", "failed") or "failed")
        if turn_id <= 0 or status not in ("done", "failed", "cancelled"):
            return False
        deep_value = result.as_dict() if hasattr(result, "as_dict") else {}
        with self._lock:
            current = next((item for item in self._turns
                            if item.id == turn_id), None)
        if current is None and self.turn_store is not None:
            getter = getattr(self.turn_store, "get", None)
            stored = getter(turn_id) if callable(getter) else None
            if isinstance(stored, dict):
                current = Turn(
                    id=turn_id, kind=str(stored.get("kind") or "tick"),
                    ts=float(stored.get("ts") or 0),
                    text=str(stored.get("text") or ""),
                    decision=dict(stored.get("decision") or {}),
                    outcome=dict(stored.get("outcome") or {}),
                    triage=dict(stored.get("triage") or {}),
                    latency_ms=int(stored.get("latency_ms") or 0),
                    dedup_key=str(stored.get("dedup_key") or ""),
                    duplicate=bool(stored.get("duplicate")),
                    status=str(stored.get("status") or "pending"))
        if current is None:
            raise RuntimeError(f"missing interaction turn: {turn_id}")
        updated_outcome = dict(current.outcome or {})
        updated_outcome["deep"] = deep_value
        updated = Turn(
            id=current.id, kind=current.kind, ts=current.ts,
            text=current.text,
            decision=dict(deep_value.get("decision") or current.decision),
            outcome=updated_outcome, triage=dict(current.triage),
            latency_ms=current.latency_ms, dedup_key=current.dedup_key,
            duplicate=current.duplicate, status=status)
        if self.unit_of_work is not None:
            accepted = self.unit_of_work.complete_deep_turn(
                turn_id=turn_id, status=status, result=deep_value,
                loop_state=loop_state)
            if accepted is False:
                return False
        else:
            tx_id = f"turn-{turn_id}-deep"
            wal_started = False
            try:
                if self.wal:
                    self.wal.begin(tx_id)
                    wal_started = True
                if self.turn_store is not None:
                    self.turn_store.upsert([updated.as_dict()])
                else:
                    with self._lock:
                        before = list(self._turns)
                        self._turns = [item for item in self._turns
                                       if item.id != turn_id] + [updated]
                    try:
                        self._save(strict=True)
                    finally:
                        with self._lock:
                            self._turns = before
                completion = {"turn_id": turn_id, "status": status,
                              "decision": updated.decision,
                              "outcome": updated.outcome,
                              "error": str(deep_value.get("error") or "")}
                if self.bus:
                    self.bus.publish("turn_completed", completion)
                if self.wal:
                    self.wal.write(tx_id, "turn_completion", completion)
                    self.wal.write(tx_id, "loop_state", loop_state)
                    self.wal.commit(tx_id)
                terminal_state = {
                    "deep": status == "done",
                    "error": str(deep_value.get("error") or "")}
                if self.checkpointer:
                    if status == "done":
                        accepted = self.checkpointer.complete(
                            turn_id, terminal_state)
                    elif status == "cancelled":
                        accepted = self.checkpointer.cancel(
                            turn_id, terminal_state)
                    else:
                        accepted = self.checkpointer.fail(
                            turn_id, terminal_state)
                    if accepted is False:
                        return False
            except Exception:
                if self.wal and wal_started:
                    try:
                        self.wal.abort(tx_id)
                    except Exception:
                        pass
                raise
        with self._lock:
            self._publish_turn(updated)
        return True

    def events_after(self, cursor: int, limit: int = 64) -> tuple[list[dict], int]:
        """Replayable stream for SSE / external consumers."""
        if not self.bus:
            return [], int(cursor)
        return self.bus.read_after(cursor, limit=limit)

    def event_cursor(self) -> int:
        return self.bus.cursor() if self.bus else 0

    def replay_events(self, cursor: int) -> tuple[list[dict], int, bool]:
        return self.bus.replay_page(cursor) if self.bus else ([], 0, cursor != 0)

    def resume_pending(self, limit: int = 8) -> list[dict]:
        """Replay a bounded batch of interrupted turns from their last node."""
        if not self.checkpointer:
            return []
        batch = max(1, min(100, int(limit)))
        with trace_scope(), self._exec_lock:
            replayed = []
            for item in self.checkpointer.pending(limit=batch):
                owns_turn = getattr(self.loop, "has_pending_turn", None)
                if callable(owns_turn) and owns_turn(int(item["turn_id"])):
                    replayed.append({"old_turn": item["turn_id"],
                                     "new_turn": item["turn_id"],
                                     "resume_from": None,
                                     "already_running": True})
                    continue
                current_phase = self.checkpointer.phase(int(item["turn_id"]))
                if current_phase in ("done", "failed", "cancelled"):
                    replayed.append({"old_turn": item["turn_id"],
                                     "new_turn": item["turn_id"],
                                     "resume_from": None,
                                     "already_terminal": True})
                    continue
                stored = item.get("state") or {}
                if stored.get("fast_action") == "entered":
                    replayed.append({"old_turn": item["turn_id"],
                                     "new_turn": item["turn_id"],
                                     "resume_from": "fast:act",
                                     "reconciliation_required": True})
                    continue
                event = dict(stored.get("event") or {})
                kind = str(event.get("kind") or stored.get("kind") or "tick")
                text = str(event.get("text") or "")
                payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
                phase = str(item.get("phase") or "")
                progress = (stored.get("graph_progress")
                            if isinstance(stored.get("graph_progress"), dict) else {})
                resume_from = None
                if progress.get("node") or phase.startswith("graph:"):
                    resume_from = str(progress.get("node") or phase.split(":", 1)[1])
                    if progress.get("status") == "completed":
                        resume_from = str(progress.get("next") or END)
                    elif resume_from == "act":
                        # An external mutation may have happened before the crash.
                        replayed.append({"old_turn": item["turn_id"],
                                         "new_turn": item["turn_id"],
                                         "resume_from": resume_from,
                                         "reconciliation_required": True})
                        continue
                event_input = {"kind": kind, "payload": {**payload, "text": text},
                               "ts": event.get("ts")}
                with self._lock:
                    published = any(turn.id == item["turn_id"] for turn in self._turns)
                get_turn = getattr(self.turn_store, "get", None)
                if not published and callable(get_turn):
                    published = get_turn(item["turn_id"]) is not None
                skip_fast = (published
                             or current_phase not in ("", "request", "observe", "triage", "fast:act"))
                try:
                    result = self._handle_locked(
                        event_input, turn_id_override=int(item["turn_id"]),
                        resume_from=resume_from, resume_state=stored,
                        skip_fast_speak=skip_fast)
                except Exception as error:
                    try:
                        self.checkpointer.fail(
                            int(item["turn_id"]), {"error": str(error)})
                    except Exception as checkpoint_error:
                        PERSISTENCE.record("interaction_resume_fail",
                                           checkpoint_error)
                    replayed.append({"old_turn": item["turn_id"],
                                     "new_turn": item["turn_id"],
                                     "resume_from": resume_from,
                                     "error": str(error)})
                    continue
                entry = {"old_turn": item["turn_id"], "new_turn": result.get("turn_id"),
                         "resume_from": resume_from}
                if result.get("retryable") or result.get("cancelled"):
                    entry.update(deferred=True, reason=result.get("code") or result.get("reason"))
                    replayed.append(entry)
                    break
                replayed.append(entry)
        return replayed

    def replay(self, turn_id: int) -> dict:
        """Reconstruct a turn from the WAL for debugging/evaluation."""
        state = self.wal.entries(f"turn-{turn_id}") if self.wal else {}
        if not state:
            return {"ok": False, "error": "no wal entry", "turn_id": turn_id}
        return {"ok": True, "turn_id": turn_id, "state": state,
                "turn": next((item.as_dict() for item in self._turns
                              if item.id == turn_id), {})}

    def snapshot(self) -> dict:
        """Single read model for the whole shell (replaces six pollers)."""
        durable = self.unit_of_work is not None and self.turn_store is not None
        cursor = 0 if durable else self.event_cursor()
        with self._lock:
            snapshot_state = getattr(self.loop, "snapshot_state", None)
            state = (snapshot_state() if callable(snapshot_state)
                     else self.loop.state.as_dict())
            turns = [turn.as_dict() for turn in reversed(self._turns[-12:])]
            spoken = dict(self._last_spoken) if self._last_spoken else None
        if durable:
            turns, spoken, cursor = self.turn_store.read_projection(12)
        # Routine heartbeats can produce turns without a spoken line, and can
        # push the last spoken turn out of the in-memory window. Keep the
        # latest turn for kind/id, but read message/expression from the
        # dedicated last-spoken record.
        latest = turns[0] if turns else {}
        if spoken is None:
            spoken = next((turn for turn in turns if has_public_outcome(turn.get("outcome") or {})),
                          None)
        outcome = (spoken or latest).get("outcome") or {}
        context = outcome.get("companion_context") or {}
        passive = bool(context or (spoken or {}).get("kind") in ("app_open", "companion_selection"))
        message = "" if passive else str(outcome.get("message") or "")
        choices = from_outcome(outcome) if message and spoken else []
        original_commands = bool(outcome.get("commands"))
        active_commands = ([item for item in (outcome.get("commands") or [])
                            if self.command_validator and self.command_validator(item)]
                           if spoken and context.get("kind") not in (None, "none") else [])
        commands = public_commands({"commands": active_commands})
        deep = outcome.get("deep")
        if (choices and isinstance(deep, dict) and deep.get("status") == "done"
                and isinstance(deep.get("outcome"), dict)):
            choices = from_outcome(deep["outcome"]) or choices
        expires_at = (min(item["expires_at"] for item in active_commands) if commands
                      else float((spoken or {}).get("ts") or 0) + (ACTION_TTL if original_commands else 300))
        offer = ({"turn_id": spoken["id"], "expires_at": expires_at, "choices": choices,
                  **({"commands": commands, "context": context} if commands else {"mode": "discussion"})}
                 if (choices or commands) and expires_at > self.clock() else {})
        return {
            "ok": True, "state": state, "turns": turns,
            "memory": self.memory.snapshot() if self.memory else {},
            "pending": self.checkpointer.pending() if self.checkpointer else [],
            "wal": self.wal_recovery,
            "metrics": self.metrics.snapshot(),
            "last": {"turn_id": latest.get("id"), "message": message,
                     "kind": latest.get("kind"), "ts": latest.get("ts"),
                     "latency_ms": latest.get("latency_ms", 0),
                     "expression": str(outcome.get("expression") or ""),
                     "offer": offer,
                     "conversation_offer": bool(passive or choices or original_commands),
                     "message_turn_id": (spoken or {}).get("id") or 0},
            "generation": latest.get("id") or 0,
            "cursor": cursor,
        }
