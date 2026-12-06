"""Unified proactive loop (OODA + dual-process gating).

Every proactive behaviour — window recognition, app function perception,
recommendations, web/local grounding, speaking, tool execution and reflection —
goes through one cycle instead of being bolted on as separate timers.

Stages:
    Observe   -> typed Observations from pluggable observers
    Triage    -> System 1: cheap rules decide skip / quick / full
    Orient    -> System 2: build a Situation from observations + memory
    Decide    -> choose one action: act(plan) | speak(line) | explore
    Act/Speak -> execute via injected adapters
    Reflect   -> write verified state / reflection back, adapt next interval

No adapters are hardcoded here; the terminal layer injects them, which keeps the
loop deterministic and testable.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from ..interaction.graph import END, NodeResult, StateGraph

log = logging.getLogger("aif.proactive.loop")


@dataclass
class Observation:
    source: str
    payload: dict[str, Any] = field(default_factory=dict)
    confidence: float = 1.0
    urgency: float = 0.0
    ts: float = 0.0

    def as_dict(self) -> dict:
        return {"source": self.source, "payload": self.payload,
                "confidence": self.confidence, "urgency": self.urgency,
                "ts": self.ts}

    @property
    def signature(self) -> str:
        data = json.dumps(self.payload, ensure_ascii=False, sort_keys=True, default=str)
        return f"{self.source}:{data[:160]}"


class Observer(Protocol):
    source: str

    def observe(self) -> Observation | None: ...


class CompositeObserver:
    def __init__(self, observers: list[Observer]):
        self.observers = observers

    def observe_all(self, *, now: float | None = None) -> list[Observation]:
        now = float(now if now is not None else time.time())
        results: list[Observation] = []
        for observer in self.observers:
            try:
                result = observer.observe()
            except Exception:
                result = None
            if result is not None:
                result.ts = result.ts or now
                results.append(result)
        return results


@dataclass
class Triage:
    mode: str  # skip | quick | full
    score: float = 0.0
    reason: str = ""
    signatures: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"mode": self.mode, "score": round(self.score, 3),
                "reason": self.reason, "signatures": self.signatures}


class TriageEngine:
    """System 1: protect critical signals, suppress routine repeats."""

    def __init__(self, *, quick_threshold: float = 0.35,
                 full_threshold: float = 0.7,
                 critical_sources: tuple[str, ...] = ("user", "alert")):
        self.quick_threshold = quick_threshold
        self.full_threshold = full_threshold
        self.critical_sources = critical_sources

    def triage(self, observations: list[Observation], state: "LoopState") -> Triage:
        signatures = [item.signature for item in observations]
        for item in observations:
            if item.source in self.critical_sources:
                return Triage("full", 1.0, "critical:" + item.source, signatures)
        changed = [item for item in observations if item.signature != state.last_signatures.get(item.source)]
        if not changed and state.last_tick_ts:
            return Triage("skip", 0.0, "nothing_changed", signatures)
        score = min(1.0, sum(min(1.0, item.urgency + item.confidence) for item in changed)
                    / max(1, len(observations) * 2))
        if score >= self.full_threshold:
            mode = "full"
        elif score >= self.quick_threshold:
            mode = "quick"
        else:
            mode = "skip"
        return Triage(mode, score, "scored", signatures)


@dataclass
class LoopState:
    last_tick_ts: float = 0.0
    last_signatures: dict[str, str] = field(default_factory=dict)
    consecutive_skips: int = 0
    interval: float = 30.0
    last_action_ts: float = 0.0
    reflections: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"last_tick_ts": self.last_tick_ts,
                "last_signatures": self.last_signatures,
                "consecutive_skips": self.consecutive_skips,
                "interval": self.interval, "last_action_ts": self.last_action_ts,
                "reflections": self.reflections[-8:]}


@dataclass
class ActionDecision:
    kind: str  # act | speak | explore
    payload: dict[str, Any] = field(default_factory=dict)
    rationale: str = ""
    confidence: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "payload": dict(self.payload),
                "rationale": self.rationale, "confidence": self.confidence}


@dataclass(frozen=True)
class DeepResult:
    """Immutable value returned by a background deep worker."""

    turn_id: int
    status: str
    ts: float
    outcome_json: str = "{}"
    situation_json: str = "{}"
    decision_json: str = "{}"
    trace_json: str = "[]"
    reflection: str = ""
    error: str = ""

    @classmethod
    def build(cls, *, turn_id: int, status: str, ts: float,
              outcome: dict | None = None, situation: dict | None = None,
              decision: dict | None = None, trace: list | None = None,
              reflection: str = "", error: str = "") -> "DeepResult":
        dump = lambda value: json.dumps(value, ensure_ascii=False, default=str)
        return cls(turn_id=int(turn_id), status=str(status), ts=float(ts),
                   outcome_json=dump(outcome or {}),
                   situation_json=dump(situation or {}),
                   decision_json=dump(decision or {}),
                   trace_json=dump(trace or []), reflection=str(reflection or "")[:200],
                   error=str(error or ""))

    def as_dict(self) -> dict[str, Any]:
        return {"ts": self.ts, "outcome": json.loads(self.outcome_json),
                "situation": json.loads(self.situation_json),
                "decision": json.loads(self.decision_json),
                "trace": json.loads(self.trace_json), "status": self.status,
                "error": self.error}


@dataclass(frozen=True)
class CheckpointWrite:
    """Immutable graph-checkpoint request produced by a deep worker."""

    turn_id: int
    phase: str
    state_json: str
    committed: Future[bool] = field(default_factory=Future, compare=False)

    @classmethod
    def build(cls, turn_id: int, phase: str,
              state: dict[str, Any] | None = None) -> "CheckpointWrite":
        return cls(int(turn_id), str(phase), json.dumps(
            state or {}, ensure_ascii=False, default=str))

    def state(self) -> dict[str, Any]:
        value = json.loads(self.state_json)
        return value if isinstance(value, dict) else {}


@dataclass(frozen=True)
class DurabilityReady:
    """Immutable notification that a turn's initial durable commit finished."""

    turn_id: int


class _QueuedCheckpointer:
    """StateGraph hook that emits values instead of touching persistence."""

    def __init__(self, output: queue.Queue, turn_id: int):
        self.output = output
        self.turn_id = int(turn_id)

    def save(self, turn_id: int, phase: str,
             state: dict[str, Any] | None = None) -> bool:
        write = CheckpointWrite.build(int(turn_id or self.turn_id), phase, state)
        self.output.put(write)
        return write.committed.result()


@dataclass
class _LoopCommand:
    name: str
    arguments: dict[str, Any]
    done: threading.Event = field(default_factory=threading.Event)
    result: dict[str, Any] = field(default_factory=dict)
    error: BaseException | None = None


@dataclass(frozen=True)
class _DeepJob:
    checkpointer: Any
    durable_ready: threading.Event | None
    terminal_sink: Callable[[DeepResult, dict[str, Any]], bool] | None = None
    epoch: int = 0


@dataclass(frozen=True)
class _DeepTask:
    observations: tuple[Observation, ...]
    triage: Triage
    state_snapshot: LoopState
    resume_json: str
    checkpointer: Any
    turn_id: int

    def resume(self) -> dict[str, Any] | None:
        value = json.loads(self.resume_json or "{}")
        return value if isinstance(value, dict) and value else None


class ProactiveLoop:
    def __init__(self, *, observers: CompositeObserver,
                 triage: TriageEngine | None = None,
                 orient: Callable[[list[Observation], Triage, LoopState], dict],
                 decide: Callable[[dict, LoopState], ActionDecision],
                 act: Callable[[dict], dict] | None = None,
                 fast_act: Callable[[dict], dict] | None = None,
                 fast_act_enabled: Callable[[], bool] | None = None,
                 speak: Callable[[dict], dict] | None = None,
                 fast_speak: Callable[[dict], dict] | None = None,
                 reflect: Callable[[dict, dict], str] | None = None,
                 state_dir: str | Path | None = None,
                 min_action_interval: float = 20.0,
                 clock=time.time, use_graph: bool = True,
                 deep_queue_limit: int = 16):
        self.observers = observers
        self.triage = triage or TriageEngine()
        self.orient = orient
        self.decide = decide
        self.act = act
        self.fast_act = fast_act
        self.fast_act_enabled = fast_act_enabled
        self.speak = speak
        self.fast_speak = fast_speak
        self.reflect = reflect
        self.use_graph = use_graph
        self.graph = self._build_graph() if use_graph else None
        self._deep_result: dict | None = None
        self._deep_epoch = 0
        self._deep_thread: threading.Thread | None = None
        self._deep_lock = threading.RLock()
        self._stop = threading.Event()
        self._commands: queue.Queue[
            _LoopCommand | DeepResult | CheckpointWrite | DurabilityReady | None
        ] = queue.Queue()
        self._writer_ident = 0
        self._lifecycle_lock = threading.RLock()
        self._deep_jobs: dict[int, _DeepJob] = {}
        self._deep_queue: deque[_DeepTask] = deque()
        self._deep_queue_limit = max(1, int(deep_queue_limit))
        self._active_turn_id = 0
        self._pending_terminal: dict[int, DeepResult] = {}
        self._shutdown_requested = False
        self.min_action_interval = min_action_interval
        self.clock = clock
        self.state = LoopState()
        self._published_state: dict[str, Any] = {}
        self._pending_events: list[Observation] = []
        self.state_path = Path(state_dir).expanduser() / "loop-state.json" if state_dir else None
        self._load_state()
        self._publish_state()
        self._writer_thread = threading.Thread(
            target=self._writer_main, name="clavis-proactive-writer", daemon=True)
        self._writer_thread.start()

    def _publish_state(self) -> None:
        # Assignment is atomic in CPython; readers receive a detached snapshot
        # and never observe the writer mutating LoopState in place.
        self._published_state = json.loads(json.dumps(
            self.state.as_dict(), ensure_ascii=False, default=str))

    def snapshot_state(self) -> dict[str, Any]:
        return json.loads(json.dumps(self._published_state, ensure_ascii=False))

    def has_pending_turn(self, turn_id: int) -> bool:
        """Report whether this process already owns a deep job for the turn."""
        return int(turn_id) in self._deep_jobs

    def _writer_main(self) -> None:
        self._writer_ident = threading.get_ident()
        while True:
            item = self._commands.get()
            if item is None:
                return
            if isinstance(item, CheckpointWrite):
                job = self._deep_jobs.get(item.turn_id)
                try:
                    accepted = (job is not None and job.checkpointer is not None
                                and job.checkpointer.save(item.turn_id, item.phase,
                                                         item.state()) is not False)
                    item.committed.set_result(accepted)
                except Exception as error:
                    item.committed.set_exception(error)
            elif isinstance(item, DurabilityReady):
                try:
                    result = self._pending_terminal.pop(item.turn_id, None)
                    if result is not None:
                        self._finalize_deep_result(result)
                    self._start_next_deep()
                except Exception:
                    log.exception("could not process turn commit %s", item.turn_id)
            elif isinstance(item, DeepResult):
                try:
                    self._receive_deep_result(item)
                except Exception as error:
                    # A disappearing state directory or checkpoint backend
                    # must not kill the sole state writer. The computed result
                    # remains non-terminal and can be recovered on restart.
                    log.warning("deep result commit failed for turn %s: %s",
                                item.turn_id, error)
            else:
                try:
                    if item.name == "event":
                        item.result = self._event_owned(**item.arguments)
                    elif item.name == "tick":
                        item.result = self._tick_owned(**item.arguments)
                    elif item.name == "restore":
                        self._restore_state_owned(item.arguments.get("state") or {})
                        item.result = {"ok": True}
                    elif item.name == "cancel_active":
                        self._shutdown_requested = True
                        self._cancel_active_jobs(
                            str(item.arguments.get("reason") or "stopped"))
                        item.result = {"ok": True}
                    else:
                        raise ValueError(f"unknown loop command: {item.name}")
                except BaseException as error:
                    item.error = error
                finally:
                    item.done.set()
            if self._shutdown_requested and self._shutdown_complete():
                return

    def _submit(self, name: str, **arguments: Any) -> dict[str, Any]:
        if threading.get_ident() == self._writer_ident:
            if name == "event":
                return self._event_owned(**arguments)
            if name == "tick":
                return self._tick_owned(**arguments)
        command = _LoopCommand(name, arguments)
        with self._lifecycle_lock:
            if self._stop.is_set() or not self._writer_thread.is_alive():
                return {"ok": False, "ran": False, "cancelled": True,
                        "reason": "loop stopped"}
            self._commands.put(command)
        command.done.wait()
        if command.error is not None:
            raise command.error
        return command.result

    def _load_state(self) -> None:
        if not self.state_path or not self.state_path.is_file():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            for key in LoopState.__dataclass_fields__:
                if key in data:
                    setattr(self.state, key, data[key])
        except (OSError, ValueError, TypeError):
            pass

    def _save_state(self) -> None:
        self._publish_state()
        if not self.state_path:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_name(self.state_path.name + ".tmp")
        with temporary.open("w", encoding="utf-8") as stream:
            stream.write(json.dumps(
                self.state.as_dict(), ensure_ascii=False, indent=2))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.state_path)

    def restore_state(self, state: dict[str, Any]) -> bool:
        """Restore a committed/rolled-back state through the sole writer."""
        result = self._submit("restore", state=dict(state or {}))
        return bool(result.get("ok"))

    def _restore_state_owned(self, state: dict[str, Any]) -> None:
        restored = self._clone_state_dict(state)
        self.state = restored
        self._save_state()

    @staticmethod
    def _clone_state_dict(value: dict[str, Any]) -> LoopState:
        return LoopState(
            last_tick_ts=float(value.get("last_tick_ts") or 0),
            last_signatures=dict(value.get("last_signatures") or {}),
            consecutive_skips=int(value.get("consecutive_skips") or 0),
            interval=float(value.get("interval") or 30),
            last_action_ts=float(value.get("last_action_ts") or 0),
            reflections=list(value.get("reflections") or []))

    def event(self, source: str, text: str = "", *, resume_from: str | None = None,
              resume_state: dict | None = None, checkpointer: Any = None,
              turn_id: int = 0, durable_ready: threading.Event | None = None,
              terminal_sink: Callable[[DeepResult, dict[str, Any]], bool] | None = None,
              skip_fast_speak: bool = False,
              **payload: Any) -> dict:
        """Queue a critical observation on the loop's single writer."""
        return self._submit(
            "event", source=source, text=text, resume_from=resume_from,
            resume_state=resume_state, checkpointer=checkpointer,
            turn_id=turn_id, durable_ready=durable_ready,
            terminal_sink=terminal_sink, skip_fast_speak=skip_fast_speak,
            payload=payload)

    def _event_owned(self, source: str, text: str = "", *,
                     resume_from: str | None = None,
                     resume_state: dict | None = None, checkpointer: Any = None,
                     turn_id: int = 0,
                     durable_ready: threading.Event | None = None,
                     terminal_sink: Callable[[DeepResult, dict[str, Any]], bool] | None = None,
                     skip_fast_speak: bool = False,
                     payload: dict[str, Any] | None = None) -> dict:
        observation = Observation(source=source, payload={"text": text, **(payload or {})},
                                  confidence=1.0, urgency=1.0)
        self._pending_events.append(observation)
        return self._tick_owned(force=True, checkpointer=checkpointer,
                                turn_id=turn_id, durable_ready=durable_ready,
                                terminal_sink=terminal_sink,
                                skip_fast_speak=skip_fast_speak,
                                resume_from=resume_from,
                                resume_state=resume_state)

    def _build_graph(self) -> StateGraph:
        """Deep cycle as explicit nodes with conditional edges."""

        def orient(state):
            situation = self.orient(
                state["observations"], state["triage_obj"], state["loop_state"])
            return NodeResult("decide", data={"situation": situation})

        def decide(state):
            decision = self.decide(state["situation"], state["loop_state"])
            kind = decision.kind
            return NodeResult(kind if kind in ("act", "speak") else END,
                              data={"decision": decision})

        def act(state):
            payload = dict(state["decision"].payload)
            payload.setdefault(
                "_execution_key", f"turn:{int(state.get('turn_id') or 0)}:act")
            outcome = self.act(payload) if self.act else {}
            return NodeResult("reflect", data={"outcome": outcome or {}})

        def speak(state):
            payload = {"decision": state["decision"], "situation": state["situation"],
                       "execution_key":
                           f"turn:{int(state.get('turn_id') or 0)}:speak"}
            outcome = self.speak(payload) if self.speak else {}
            return NodeResult("reflect", data={"outcome": outcome or {}})

        def reflect(state):
            if self.reflect and state.get("outcome"):
                note = self.reflect(state["situation"], state["outcome"])
                if note:
                    return NodeResult(END, data={"reflection": str(note)[:200]})
            return NodeResult(END)

        return StateGraph({"orient": orient, "decide": decide, "act": act,
                           "speak": speak, "reflect": reflect}, "orient")

    @staticmethod
    def _clone_state(state: LoopState) -> LoopState:
        return ProactiveLoop._clone_state_dict(state.as_dict())

    @staticmethod
    def _decision_dict(decision: Any) -> dict[str, Any]:
        if isinstance(decision, ActionDecision):
            return decision.as_dict()
        if isinstance(decision, dict):
            return dict(decision)
        return {}

    @classmethod
    def _graph_checkpoint(cls, node: str,
                          state: dict[str, Any]) -> dict[str, Any]:
        graph_state: dict[str, Any] = {}
        for key in ("situation", "outcome", "reflection"):
            if key in state:
                graph_state[key] = state[key]
        if "decision" in state:
            graph_state["decision"] = cls._decision_dict(state["decision"])
        return {"at": node, "graph_state": graph_state}

    @staticmethod
    def _restore_graph_state(resume: dict | None) -> dict[str, Any]:
        stored = (resume or {}).get("state") or {}
        restored = stored.get("graph_state") if isinstance(stored, dict) else {}
        restored = dict(restored) if isinstance(restored, dict) else {}
        decision = restored.get("decision")
        if isinstance(decision, dict) and decision.get("kind"):
            restored["decision"] = ActionDecision(
                kind=str(decision.get("kind") or "explore"),
                payload=dict(decision.get("payload") or {}),
                rationale=str(decision.get("rationale") or ""),
                confidence=float(decision.get("confidence") or 0))
        return restored

    def _run_deep(self, observations: tuple[Observation, ...], triage: Triage,
                  state_snapshot: LoopState, resume: dict | None = None,
                  checkpointer: Any = None, turn_id: int = 0) -> None:
        """Compute a frozen result; only the writer thread applies it."""
        if self._stop.is_set():
            self._commands.put(DeepResult.build(
                turn_id=turn_id, status="cancelled", ts=self.clock(),
                error="loop stopped"))
            return
        try:
            reflection = ""
            if self.graph:
                graph_state = {
                    "turn_id": turn_id, "observations": list(observations),
                    "triage_obj": triage, "loop_state": state_snapshot,
                    **self._restore_graph_state(resume)}
                result = self.graph.run(
                    graph_state, checkpointer=checkpointer, turn_id=turn_id,
                    checkpoint_state=self._graph_checkpoint,
                    resume_from=(resume or {}).get("from"),
                    should_cancel=self._stop.is_set)
                situation = graph_state.get("situation", {})
                outcome = graph_state.get("outcome", {})
                decision = graph_state.get("decision")
                reflection = str(graph_state.get("reflection") or "")
                trace = result.get("trace", [])
                if result.get("status") == "error":
                    raise RuntimeError(str(result.get("error") or "graph failed"))
                graph_status = str(result.get("status") or "done")
            else:
                situation = self.orient(list(observations), triage, state_snapshot)
                decision = self.decide(situation, state_snapshot)
                outcome: dict[str, Any] = {}
                if self._stop.is_set():
                    pass
                elif decision.kind == "act" and self.act:
                    outcome = self.act(decision.payload) or {}
                elif decision.kind == "speak" and self.speak:
                    outcome = self.speak({"decision": decision,
                                          "situation": situation}) or {}
                elif decision.kind == "explore":
                    outcome = {"explore": True, "payload": decision.payload}
                if outcome and self.reflect:
                    reflection = str(self.reflect(situation, outcome) or "")[:200]
                trace = []
                graph_status = "done"
            status = ("cancelled" if self._stop.is_set()
                      else "waiting" if graph_status == "waiting" else "done")
            self._commands.put(DeepResult.build(
                turn_id=turn_id, status=status, ts=self.clock(), outcome=outcome,
                situation=situation, decision=self._decision_dict(decision),
                trace=trace, reflection=reflection,
                error="loop stopped" if status == "cancelled" else ""))
        except BaseException as error:
            self._commands.put(DeepResult.build(
                turn_id=turn_id, status="cancelled" if self._stop.is_set() else "failed",
                ts=self.clock(),
                outcome={"error": str(error)}, error=str(error)))

    def _receive_deep_result(self, result: DeepResult) -> None:
        with self._deep_lock:
            self._deep_thread = None
            self._active_turn_id = 0
        try:
            if result.status == "waiting":
                self._deep_jobs.pop(result.turn_id, None)
                return
            self._finalize_deep_result(result)
        finally:
            self._start_next_deep()

    def _finalize_deep_result(self, result: DeepResult) -> None:
        job = self._deep_jobs.pop(result.turn_id, None)
        if job is not None and not getattr(job.durable_ready, "committed", True):
            return
        current_epoch = job is None or job.epoch == self._deep_epoch
        proposed_state = self.state.as_dict()
        if result.status == "done" and current_epoch and result.reflection:
            proposed_state["reflections"] = [
                *list(proposed_state.get("reflections") or []),
                result.reflection][-8:]
        accepted = True
        if job is not None and job.terminal_sink is not None:
            try:
                accepted = job.terminal_sink(result, proposed_state) is not False
            except Exception as error:
                accepted = False
                log.warning("deep terminal commit failed for turn %s: %s",
                            result.turn_id, error)
        elif job is not None and job.checkpointer is not None and result.turn_id:
            terminal_state = {"deep": result.status == "done",
                              "error": result.error}
            if result.status == "done":
                accepted = job.checkpointer.complete(
                    result.turn_id, terminal_state) is not False
            elif result.status == "cancelled":
                accepted = job.checkpointer.cancel(
                    result.turn_id, terminal_state) is not False
            else:
                accepted = job.checkpointer.fail(
                    result.turn_id, terminal_state) is not False
        if not accepted or result.status != "done" or not current_epoch:
            return
        self._deep_result = result.as_dict()
        self.state = self._clone_state_dict(proposed_state)
        self._save_state()

    def _watch_durability(self, turn_id: int,
                          ready: threading.Event) -> None:
        ready.wait()
        self._commands.put(DurabilityReady(turn_id))

    def _queue_deep_task(self, task: _DeepTask, *, checkpointer: Any,
                         durable_ready: threading.Event | None,
                         terminal_sink: Callable[[DeepResult, dict[str, Any]], bool] | None
                         ) -> None:
        if task.turn_id and (checkpointer is not None or terminal_sink is not None):
            self._deep_jobs[task.turn_id] = _DeepJob(
                checkpointer=checkpointer, durable_ready=durable_ready,
                terminal_sink=terminal_sink, epoch=self._deep_epoch)
            if durable_ready is not None and not durable_ready.is_set():
                threading.Thread(
                    target=self._watch_durability,
                    args=(task.turn_id, durable_ready),
                    name=f"clavis-proactive-durable-{task.turn_id}",
                    daemon=True).start()
        self._deep_queue.append(task)
        self._start_next_deep()

    def _start_next_deep(self) -> None:
        with self._deep_lock:
            if self._deep_thread is not None:
                return
            while self._deep_queue and not self._stop.is_set():
                task = self._deep_queue[0]
                job = self._deep_jobs.get(task.turn_id)
                ready = job.durable_ready if job is not None else None
                if ready is not None and not ready.is_set():
                    return
                self._deep_queue.popleft()
                if getattr(ready, "committed", True):
                    break
                self._deep_jobs.pop(task.turn_id, None)
            else:
                return
            self._active_turn_id = task.turn_id
            self._deep_thread = threading.Thread(
                target=self._run_deep,
                args=(task.observations, task.triage, task.state_snapshot,
                      task.resume(), task.checkpointer, task.turn_id),
                name=f"clavis-proactive-deep-{task.turn_id or 'internal'}",
                daemon=True)
            self._deep_thread.start()

    def _cancel_active_jobs(self, reason: str) -> None:
        queued_ids = [task.turn_id for task in self._deep_queue]
        self._deep_queue.clear()
        for turn_id in queued_ids:
            result = DeepResult.build(
                turn_id=turn_id, status="cancelled", ts=self.clock(), error=reason)
            job = self._deep_jobs.get(turn_id)
            if (job is not None and job.durable_ready is not None
                    and not job.durable_ready.is_set()):
                self._pending_terminal[turn_id] = result
            else:
                self._finalize_deep_result(result)

    def _shutdown_complete(self) -> bool:
        with self._deep_lock:
            active = self._deep_thread is not None
        return (not active and not self._deep_queue and not self._deep_jobs
                and not self._pending_terminal)

    def stop(self, timeout: float = 3.0) -> bool:
        """Stop workers and terminate every unfinished turn explicitly."""
        wait = max(0.1, float(timeout))
        deadline = time.monotonic() + wait
        with self._lifecycle_lock:
            if not self._writer_thread.is_alive():
                return True
            first_stop = not self._stop.is_set()
            self._stop.set()
            command = (_LoopCommand("cancel_active", {"reason": "loop stopped"})
                       if first_stop else None)
            if command is not None:
                self._commands.put(command)
        if command is not None:
            command.done.wait(wait)
        self._writer_thread.join(max(0.0, deadline - time.monotonic()))
        return not self._writer_thread.is_alive()

    def _finish_tick(self, observations: list[Observation], now: float) -> None:
        for item in observations:
            self.state.last_signatures[item.source] = item.signature
        self.state.consecutive_skips = 0
        self.state.interval = 30.0
        self.state.last_tick_ts = now
        self._save_state()

    def tick(self, *, now: float | None = None, force: bool = False,
             checkpointer: Any = None, turn_id: int = 0,
             durable_ready: threading.Event | None = None,
             terminal_sink: Callable[[DeepResult, dict[str, Any]], bool] | None = None,
             resume_from: str | None = None,
             resume_state: dict | None = None,
             skip_fast_speak: bool = False) -> dict:
        """Run a cycle on the loop's single state-owning writer."""
        return self._submit(
            "tick", now=now, force=force, checkpointer=checkpointer,
            turn_id=turn_id, durable_ready=durable_ready,
            terminal_sink=terminal_sink, resume_from=resume_from,
            resume_state=resume_state, skip_fast_speak=skip_fast_speak)

    def _tick_owned(self, *, now: float | None = None, force: bool = False,
                    checkpointer: Any = None, turn_id: int = 0,
                    durable_ready: threading.Event | None = None,
                    terminal_sink: Callable[[DeepResult, dict[str, Any]], bool] | None = None,
                    resume_from: str | None = None,
                    resume_state: dict | None = None,
                    skip_fast_speak: bool = False) -> dict:
        if self._stop.is_set():
            return {"ok": False, "ran": False, "cancelled": True, "reason": "loop stopped"}
        now = float(now if now is not None else self.clock())
        observations = self.observers.observe_all(now=now)
        if self._pending_events:
            observations.extend(self._pending_events)
            self._pending_events = []
        triage = self.triage.triage(observations, self.state)
        is_resume = resume_state is not None or resume_from is not None
        if is_resume:
            triage = Triage("full", 1.0, "resume", [
                item.signature for item in observations])

        def save_action_progress(status: str) -> None:
            if checkpointer is not None and turn_id:
                if checkpointer.save(turn_id, "fast:act", {"fast_action": status}) is False:
                    raise RuntimeError("fast action checkpoint rejected")

        def uncertain_action() -> dict:
            return {"ok": False, "ran": True, "reconciliation_required": True,
                    "triage": triage.as_dict(), "decision": {"kind": "act"},
                    "outcome": {"status": "uncertain",
                                "error": "action outcome requires reconciliation"}}

        if (triage.mode == "full" and self.fast_act is not None
                and not is_resume
                and triage.reason == "critical:click"
                and (self.fast_act_enabled is None or self.fast_act_enabled())):
            save_action_progress("entered")
            try:
                fast_outcome = self.fast_act({
                    "observations": [item.as_dict() for item in observations],
                    "triage": triage.as_dict()}) or {}
            except Exception:
                log.exception("fast action failed for turn %s", turn_id)
                return uncertain_action()
            if fast_outcome:
                self.state.last_action_ts = now
                if self.fast_speak is not None:
                    try:
                        spoken = self.fast_speak({
                            "observations": [item.as_dict() for item in observations],
                            "triage": triage.as_dict()}) or {}
                    except Exception:
                        spoken = {}
                    if isinstance(spoken, dict) and spoken.get("message"):
                        fast_outcome = {**fast_outcome, **spoken,
                                        "action": fast_outcome}
                if self.reflect and fast_outcome.get("status") == "executed":
                    note = self.reflect({"triage": triage.as_dict()}, fast_outcome)
                    if note:
                        self.state.reflections.append(str(note)[:200])
                self._finish_tick(observations, now)
                return {"ok": fast_outcome.get("status") not in ("failed", "denied", "cancelled"),
                        "ran": True, "fast_act": fast_outcome,
                        "triage": triage.as_dict(),
                        "decision": {"kind": "act", "rationale": "fast critical action"},
                        "outcome": fast_outcome,
                        "reflections": self.state.reflections[-4:],
                        "next_interval": self.state.interval}
            save_action_progress("no_action")

        if triage.mode == "skip" and not force:
            self.state.consecutive_skips += 1
            self.state.interval = min(1800.0, self.state.interval * 1.3)
            self.state.last_tick_ts = now
            self._save_state()
            return {"ok": True, "ran": False, "reason": triage.reason,
                    "triage": triage.as_dict(), "next_interval": self.state.interval}

        if triage.mode == "full":
            if len(self._deep_queue) >= self._deep_queue_limit:
                return {"ok": False, "ran": False, "retryable": True,
                        "code": "deep_queue_full", "error": "deep execution queue is full",
                        "triage": triage.as_dict()}
            critical = str(triage.reason).startswith("critical:")
            if critical:
                # A new critical event must not be answered by an older deep
                # result: that swallowed app_open/wake events entirely.
                self._deep_result = None
                self._deep_epoch += 1
            cached = None if is_resume else self._deep_result
            if cached and now - float(cached.get("ts") or 0) < 120:
                self._deep_result = None
                self._finish_tick(observations, now)
                # The fast path already owns the user-visible reply for this
                # turn. Deep results are internal state, not a second message.
                outcome = dict(cached.get("outcome") or {})
                internal = {key: outcome.pop(key)
                            for key in ("message", "expression") if key in outcome}
                return {"ok": True, "ran": True, "cached": True,
                        "triage": triage.as_dict(), "outcome": outcome,
                        "internal": internal, "published_by": "fast",
                        "decision": cached.get("decision", {}),
                        "reflections": self.state.reflections[-4:],
                        "next_interval": self.state.interval}
            deep_started = False
            if not self._stop.is_set():
                frozen_observations = tuple(
                    Observation(source=item.source,
                                payload=json.loads(json.dumps(
                                    item.payload, ensure_ascii=False, default=str)),
                                confidence=float(item.confidence),
                                urgency=float(item.urgency), ts=float(item.ts))
                    for item in observations)
                frozen_triage = Triage(
                    mode=triage.mode, score=float(triage.score),
                    reason=triage.reason, signatures=list(triage.signatures))
                graph_checkpointer = (_QueuedCheckpointer(
                    self._commands, turn_id)
                    if turn_id and checkpointer is not None else None)
                resume = ({"from": resume_from, "state": resume_state or {}}
                          if is_resume else None)
                task = _DeepTask(
                    frozen_observations, frozen_triage,
                    self._clone_state(self.state),
                    json.dumps(resume or {}, ensure_ascii=False, default=str),
                    graph_checkpointer, int(turn_id))
                self._queue_deep_task(
                    task, checkpointer=checkpointer,
                    durable_ready=durable_ready,
                    terminal_sink=terminal_sink)
                deep_started = True
            immediate: dict[str, Any] = {}
            if self.fast_speak and not skip_fast_speak:
                try:
                    immediate = self.fast_speak({
                        "observations": [item.as_dict() for item in observations],
                        "triage": triage.as_dict()}) or {}
                except Exception:
                    pass
            self._finish_tick(observations, now)
            return {"ok": True, "ran": True, "pending": True,
                    "deep_started": deep_started,
                    "triage": triage.as_dict(), "outcome": immediate,
                    "reflections": self.state.reflections[-4:],
                    "next_interval": self.state.interval}

        situation = self.orient(observations, triage, self.state)
        decision = self.decide(situation, self.state)
        outcome: dict[str, Any] = {}
        can_act = now - self.state.last_action_ts >= self.min_action_interval
        if decision.kind == "act" and self.act and can_act:
            save_action_progress("entered")
            try:
                outcome = self.act(decision.payload) or {}
            except Exception:
                log.exception("action failed for turn %s", turn_id)
                return uncertain_action()
        elif decision.kind == "speak" and self.speak and can_act:
            outcome = self.speak({"decision": decision, "situation": situation}) or {}
        elif decision.kind == "explore":
            outcome = {"explore": True, "payload": decision.payload}
        if outcome:
            self.state.last_action_ts = now
            if self.reflect:
                note = self.reflect(situation, outcome)
                if note:
                    self.state.reflections.append(str(note)[:200])
        self._finish_tick(observations, now)
        return {"ok": True, "ran": True, "triage": triage.as_dict(),
                "situation": situation, "decision": {
                    "kind": decision.kind, "rationale": decision.rationale,
                    "confidence": round(decision.confidence, 3),
                    "payload": decision.payload},
                "outcome": outcome, "reflections": self.state.reflections[-4:],
                "next_interval": self.state.interval}
