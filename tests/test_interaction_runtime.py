from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from aif.aip import LoopbackTransport
from aif.interaction import InteractionEvent, InteractionRuntime, Turn
from aif.proactive import ActionDecision, CompositeObserver, Observation, ProactiveLoop, TriageEngine


class FakeObserver:
    source = "window"

    def __init__(self, payload):
        self.payload = payload

    def observe(self):
        return Observation(source=self.source, payload=self.payload, urgency=0.1, ts=1.0)


def make_loop(temp):
    return ProactiveLoop(
        observers=CompositeObserver([FakeObserver({"app": "a"})]),
        orient=lambda obs, t, s: {"n": len(obs)},
        decide=lambda s, st: ActionDecision("speak", {"text": "hi"}, "test", 0.8),
        speak=lambda p: {"message": "hi", "expression": "cheer"},
        state_dir=Path(temp), clock=lambda: 1000.0)


class InteractionRuntimeTests(unittest.TestCase):
    def test_deep_overload_preserves_the_interrupted_turn_for_retry(self):
        release = threading.Event()
        entered = threading.Event()

        def orient(*_args):
            entered.set()
            release.wait(4)
            return {}

        with tempfile.TemporaryDirectory() as temp:
            loop = ProactiveLoop(
                observers=CompositeObserver([]), orient=orient,
                decide=lambda *_args: ActionDecision("explore"),
                deep_queue_limit=1)
            runtime = InteractionRuntime(loop, state_dir=temp)
            self.addCleanup(runtime.close)
            try:
                first = runtime.handle({"kind": "user", "text": "first"})
                self.assertTrue(first["deep_started"])
                self.assertTrue(entered.wait(1))
                queued = runtime.handle({"kind": "user", "text": "queued"})
                self.assertTrue(queued["deep_started"])
                overload = runtime.handle({"kind": "user", "text": "overload"})
                self.assertTrue(overload["retryable"])
                self.assertEqual(overload["code"], "deep_queue_full")
                checkpoint = runtime.checkpointer
                progress = {"graph_progress": {"node": "orient", "status": "entered"}}
                checkpoint.save(99, "graph:orient", progress)
                replayed = runtime.resume_pending()
                self.assertTrue(replayed[0]["deferred"])
                self.assertEqual(checkpoint.phase(99), "graph:orient")
                self.assertEqual(checkpoint.last_state(99), progress)
            finally:
                release.set()
                self.assertTrue(loop.stop(timeout=3))

    def test_uncertain_fast_action_has_durable_intent_and_is_not_repeated(self):
        with tempfile.TemporaryDirectory() as temp:
            observed_phases = []

            def fast_act(_payload):
                observed_phases.append(runtime.checkpointer.phase(1))
                raise RuntimeError("adapter stopped before reporting the result")

            loop = ProactiveLoop(
                observers=CompositeObserver([]),
                triage=TriageEngine(critical_sources=("click",)),
                orient=lambda *_args: {}, decide=lambda *_args: ActionDecision("explore"),
                fast_act=fast_act)
            runtime = InteractionRuntime(loop, state_dir=temp)
            try:
                with patch("aif.proactive.loop.log.exception"):
                    result = runtime.handle({"kind": "click"})
                self.assertTrue(result["reconciliation_required"])
                self.assertEqual(runtime.checkpointer.phase(result["turn_id"]), "fast:act")
                self.assertTrue(runtime.resume_pending()[0]["reconciliation_required"])
                self.assertEqual(observed_phases, ["fast:act"])
            finally:
                loop.stop()
                runtime.close()

    def test_single_entry_point_records_turns(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = InteractionRuntime(make_loop(temp), state_dir=temp, clock=lambda: 1000.0)
            result = runtime.handle({"kind": "tick"})
            self.assertIn("turn_id", result)
            self.assertEqual(runtime.snapshot()["last"]["message"], "hi")
            self.assertEqual(len(runtime.snapshot()["turns"]), 1)

    def test_user_event_becomes_turn(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = InteractionRuntime(make_loop(temp), state_dir=temp, clock=lambda: 1000.0)
            runtime.handle({"kind": "tick"})
            result = runtime.handle({"kind": "wake", "text": "你好"})
            self.assertEqual(result["turn_id"], 2)
            self.assertEqual(runtime.snapshot()["last"]["kind"], "wake")

    def test_repeated_app_open_is_deduplicated(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = InteractionRuntime(make_loop(temp), state_dir=temp, clock=lambda: 1000.0)
            window = {"app_id": "ai.opencode.desktop", "title": "OpenCode"}
            first = runtime.handle({"kind": "app_open", "window": window, "text": "OpenCode"})
            second = runtime.handle({"kind": "app_open", "window": window, "text": "OpenCode"})
            self.assertFalse(first.get("duplicate"))
            self.assertTrue(second.get("duplicate"))
            self.assertEqual(len(runtime.snapshot()["turns"]), 1)

    def test_internal_result_does_not_clear_last_message(self):
        with tempfile.TemporaryDirectory() as temp:
            loop = make_loop(temp)
            runtime = InteractionRuntime(loop, state_dir=temp, clock=lambda: 1000.0)
            runtime.handle({"kind": "tick"})
            self.assertEqual(runtime.snapshot()["last"]["message"], "hi")
            # Production returns a dict here, not the boolean used by the old test.
            loop.tick = lambda force=False, **kwargs: {"ok": True, "ran": False,
                                             "internal": {"message": "hidden",
                                                          "expression": "curious"},
                                             "outcome": {}}
            for _ in range(3):
                result = runtime.handle({"kind": "tick"})
                self.assertTrue(result.get("internal"))
                self.assertEqual(result.get("turn_id"), 1)
            self.assertEqual(runtime.snapshot()["last"]["message"], "hi")

    def test_resume_skips_fast_speak_and_keeps_message(self):
        class State:
            def as_dict(self):
                return {}

        class Loop:
            state = State()

            def __init__(self):
                self.skip_values = []

            def event(self, *args, **kwargs):
                self.skip_values.append(kwargs.get("skip_fast_speak"))
                return {"ok": True, "pending": True, "deep_started": False,
                        "outcome": {}}

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            from aif.interaction.checkpoint import TurnCheckpointer
            from aif.interaction.turns import TurnStore

            checkpoint = TurnCheckpointer(path)
            turns = TurnStore(path)
            turns.upsert([{"id": 5, "kind": "app_open", "ts": 1.0,
                           "outcome": {"message": "old", "expression": "cheer"},
                           "status": "pending"},
                          {"id": 6, "kind": "wake", "ts": 2.0,
                           "outcome": {"message": "new"}}])
            checkpoint.save(5, "request", {
                "event": {"kind": "app_open", "text": "x", "payload": {}}})
            checkpoint.save(5, "observe", {})
            checkpoint.save(5, "triage", {})
            loop = Loop()
            runtime = InteractionRuntime(loop, checkpointer=checkpoint,
                                         turn_store=turns, clock=lambda: 1.0)
            replayed = runtime.resume_pending()
            self.assertEqual(replayed[0]["new_turn"], 5)
            self.assertEqual(loop.skip_values, [True])
            stored = turns.get(5)
            self.assertEqual(stored["outcome"]["message"], "old")
            self.assertEqual(stored["outcome"]["expression"], "cheer")
            self.assertEqual(runtime.snapshot()["last"]["turn_id"], 6)
            self.assertEqual(runtime.snapshot()["last"]["message"], "new")
            turns.close()

    def test_resume_batch_is_bounded(self):
        class State:
            def as_dict(self):
                return {}

        class Loop:
            state = State()

            def event(self, *args, **kwargs):
                return {"ok": True, "pending": False,
                        "outcome": {"message": "ok"}}

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            from aif.interaction.checkpoint import TurnCheckpointer

            checkpoint = TurnCheckpointer(path)
            for turn_id in range(1, 11):
                checkpoint.save(turn_id, "request", {
                    "event": {"kind": "wake", "text": f"m{turn_id}", "payload": {}}})
                checkpoint.save(turn_id, "observe", {})
                checkpoint.save(turn_id, "triage", {})
            runtime = InteractionRuntime(Loop(), checkpointer=checkpoint,
                                         clock=lambda: 1.0)
            replayed = runtime.resume_pending(limit=8)
            self.assertEqual(len(replayed), 8)
            self.assertEqual(len(checkpoint.pending(limit=100)), 2)

    def test_resume_isolates_failed_turns(self):
        class State:
            def as_dict(self):
                return {}

        class Loop:
            state = State()

            def event(self, *args, **kwargs):
                text = args[1] if len(args) > 1 else kwargs.get("text", "")
                if text == "bad":
                    raise RuntimeError("boom")
                return {"ok": True, "pending": True, "deep_started": False,
                        "outcome": {"message": "ok"}}

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            from aif.interaction.checkpoint import TurnCheckpointer

            checkpoint = TurnCheckpointer(path)
            for turn_id, text in ((7, "bad"), (8, "good")):
                checkpoint.save(turn_id, "request", {
                    "event": {"kind": "wake", "text": text, "payload": {}}})
                checkpoint.save(turn_id, "observe", {})
                checkpoint.save(turn_id, "triage", {})
            runtime = InteractionRuntime(Loop(), checkpointer=checkpoint,
                                         clock=lambda: 1.0)
            replayed = runtime.resume_pending()
            self.assertEqual(len(replayed), 2)
            bad = next(item for item in replayed if item["old_turn"] == 7)
            self.assertIn("error", bad)
            self.assertEqual(checkpoint.phase(7), "failed")
            self.assertNotEqual(checkpoint.phase(8), "failed")

    def test_pending_deep_turn_is_not_marked_complete(self):
        class Loop:
            def tick(self, **kwargs):
                return {"ok": True, "pending": True, "deep_started": True,
                        "outcome": {}}

        class Checkpointer:
            def __init__(self):
                self.events = []

            def save(self, turn_id, phase, state=None):
                self.events.append(("save", phase))

            def complete(self, turn_id, state=None):
                self.events.append(("complete",))

            def pending(self):
                return []

        checkpointer = Checkpointer()
        runtime = InteractionRuntime(Loop(), checkpointer=checkpointer,
                                     clock=lambda: 1000.0)
        runtime.handle({"kind": "tick"})
        self.assertNotIn(("complete",), checkpointer.events)
        self.assertEqual(checkpointer.events[-1], ("save", "triage"))

    def test_completed_turn_marks_checkpoint_done(self):
        class Loop:
            def tick(self, **kwargs):
                return {"ok": True, "outcome": {"message": "hi"}}

        class Checkpointer:
            def __init__(self):
                self.completed = 0

            def save(self, turn_id, phase, state=None):
                pass

            def complete(self, turn_id, state=None):
                self.completed += 1

            def pending(self):
                return []

        checkpointer = Checkpointer()
        runtime = InteractionRuntime(Loop(), checkpointer=checkpointer,
                                     clock=lambda: 1000.0)
        runtime.handle({"kind": "tick"})
        self.assertEqual(checkpointer.completed, 1)

    def test_snapshot_is_not_blocked_by_slow_turn(self):
        with tempfile.TemporaryDirectory() as temp:
            loop = make_loop(temp)
            errors = []

            def slow_tick(force=False, **kwargs):
                time.sleep(0.6)
                return {"ok": True, "ran": True, "outcome": {"message": "slow"}}

            loop.tick = slow_tick
            runtime = InteractionRuntime(loop, state_dir=temp, clock=lambda: 1000.0)
            def run_slow_turn():
                try:
                    runtime.handle({"kind": "tick"})
                except Exception as error:
                    errors.append(error)

            thread = threading.Thread(target=run_slow_turn)
            thread.start()
            time.sleep(0.1)
            started = time.time()
            snapshot = runtime.snapshot()
            elapsed = time.time() - started
            thread.join(timeout=3)
            self.assertEqual(errors, [])
            self.assertLess(elapsed, 0.3)
            self.assertTrue(snapshot["ok"])

    def test_terminal_checkpoint_follows_all_durable_sinks(self):
        order = []

        class Loop:
            state = type("State", (), {"as_dict": lambda self: {}})()

            def tick(self, **kwargs):
                return {"ok": True, "outcome": {"message": "hi"}}

        class Store:
            def upsert(self, turns):
                list(turns)
                order.append("store")

        class Bus:
            def publish(self, kind, value):
                order.append("bus")

        class Wal:
            def begin(self, tx_id):
                order.append("wal-begin")

            def write(self, tx_id, key, value):
                order.append("wal-write:" + key)

            def commit(self, tx_id):
                order.append("wal-commit")

            def abort(self, tx_id):
                order.append("wal-abort")

            def entries(self, tx_id):
                return {}

        class Checkpointer:
            def save(self, turn_id, phase, state=None):
                order.append("checkpoint:" + phase)

            def complete(self, turn_id, state=None):
                order.append("checkpoint:done")

            def fail(self, turn_id, state=None):
                order.append("checkpoint:failed")

            def pending(self):
                return []

        runtime = InteractionRuntime(Loop(), checkpointer=Checkpointer(),
                                     clock=lambda: 1000.0)
        runtime.turn_store = Store()
        runtime.bus = Bus()
        runtime.wal = Wal()
        runtime.handle({"kind": "tick"})
        terminal = order.index("checkpoint:done")
        self.assertLess(order.index("store"), terminal)
        self.assertLess(order.index("bus"), terminal)
        self.assertLess(order.index("wal-commit"), terminal)

    def test_durable_failure_marks_turn_failed_after_abort(self):
        order = []
        gate = []

        class Loop:
            state = type("State", (), {"as_dict": lambda self: {}})()

            def tick(self, **kwargs):
                gate.append(kwargs["durable_ready"])
                return {"ok": True, "outcome": {}}

        class BrokenStore:
            def upsert(self, turns):
                raise OSError("disk full")

        class Wal:
            def begin(self, tx_id):
                pass

            def abort(self, tx_id):
                order.append("abort")

        class Checkpointer:
            def save(self, turn_id, phase, state=None):
                pass

            def fail(self, turn_id, state=None):
                order.append("failed")

            def pending(self):
                return []

        runtime = InteractionRuntime(Loop(), checkpointer=Checkpointer(),
                                     clock=lambda: 1000.0)
        runtime.turn_store = BrokenStore()
        runtime.wal = Wal()
        with self.assertRaisesRegex(OSError, "disk full"):
            runtime.handle({"kind": "tick"})
        self.assertEqual(order, ["abort", "failed"])
        self.assertTrue(gate[0].is_set())

    def test_resume_pending_replays_through_handle(self):
        with tempfile.TemporaryDirectory() as temp:
            loop = make_loop(temp)
            runtime = InteractionRuntime(loop, state_dir=temp, clock=lambda: 1000.0)
            runtime.checkpointer.save(99, "request", {
                "event": {"kind": "wake", "text": "resume-me",
                          "payload": {"window": {"id": 1}}}})
            runtime.checkpointer.save(99, "observe", {})
            runtime.checkpointer.save(99, "triage", {})
            replayed = runtime.resume_pending()
            self.assertEqual(len(replayed), 1)
            self.assertEqual(replayed[0]["old_turn"], 99)
            self.assertEqual(len(runtime.snapshot()["turns"]), 1)
            self.assertEqual(runtime.snapshot()["last"]["kind"], "wake")
            deadline = time.time() + 2
            while runtime.checkpointer.pending() and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(runtime.checkpointer.pending(), [])

    def test_empty_tick_keeps_last_spoken_message(self):
        with tempfile.TemporaryDirectory() as temp:
            loop = make_loop(temp)
            runtime = InteractionRuntime(loop, state_dir=temp, clock=lambda: 1000.0)
            runtime.handle({"kind": "tick"})
            first = runtime.snapshot()
            self.assertEqual(first["last"]["message"], "hi")
            loop.tick = lambda force=False, **kwargs: {"ok": True, "ran": True,
                                             "outcome": {"message": ""}}
            runtime.handle({"kind": "tick"})
            snapshot = runtime.snapshot()
            self.assertEqual(snapshot["last"]["message"], "hi")
            self.assertEqual(snapshot["last"]["message_turn_id"], first["generation"])

    def test_concurrent_handle_allocates_unique_turns(self):
        with tempfile.TemporaryDirectory() as temp:
            loop = make_loop(temp)
            original_event = loop.event

            def slow_event(*args, **kwargs):
                time.sleep(0.01)
                return original_event(*args, **kwargs)

            loop.event = slow_event
            runtime = InteractionRuntime(loop, state_dir=temp, clock=lambda: 1000.0)
            results = []

            def worker(index):
                results.append(runtime.handle(
                    {"kind": "wake", "text": f"message-{index}"}))

            threads = [threading.Thread(target=worker, args=(index,))
                       for index in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)
            ids = [item["turn_id"] for item in results]
            self.assertEqual(len(ids), 8)
            self.assertEqual(len(set(ids)), 8)
            self.assertEqual(len(runtime.snapshot()["turns"]), 8)
            self.assertEqual(runtime._next_id, 9)

    def test_last_spoken_survives_many_empty_ticks(self):
        with tempfile.TemporaryDirectory() as temp:
            loop = make_loop(temp)
            runtime = InteractionRuntime(loop, state_dir=temp, clock=lambda: 1000.0)
            runtime.handle({"kind": "tick"})
            loop.tick = lambda force=False, **kwargs: {"ok": True, "ran": True,
                                             "outcome": {"message": ""}}
            for _ in range(40):
                runtime.handle({"kind": "tick"})
            snapshot = runtime.snapshot()
            self.assertEqual(snapshot["last"]["message"], "hi")
            self.assertEqual(snapshot["last"]["message_turn_id"], 1)

    def test_snapshot_last_exposes_expression(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = InteractionRuntime(make_loop(temp), state_dir=temp, clock=lambda: 1000.0)
            runtime.handle({"kind": "tick"})
            snapshot = runtime.snapshot()
            self.assertEqual(snapshot["last"]["expression"], "cheer")

    def test_choice_offer_is_bound_to_spoken_turn_and_expires(self):
        with tempfile.TemporaryDirectory() as temp:
            now = [1000.0]
            loop = make_loop(temp)
            loop.tick = lambda **_: {"ok": True, "outcome": {
                "message": "Want to choose?", "choices": ["checklist", "run_shell", "next_step"]}}
            runtime = InteractionRuntime(loop, state_dir=temp, clock=lambda: now[0])
            self.addCleanup(runtime.close)
            spoken = runtime.handle({"kind": "tick"})
            now[0] += 30
            loop.tick = lambda **_: {"ok": True, "outcome": {}}
            runtime.handle({"kind": "tick"})
            last = runtime.snapshot()["last"]
            self.assertEqual(last["offer"]["turn_id"], spoken["turn_id"])
            self.assertEqual(last["offer"]["choices"], ["checklist", "next_step"])
            now[0] += 300
            expired = runtime.snapshot()["last"]
            self.assertEqual(expired["offer"], {})
            self.assertTrue(expired["conversation_offer"])

    def test_snapshot_is_one_read_model(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = InteractionRuntime(make_loop(temp), state_dir=temp, clock=lambda: 1000.0)
            runtime.handle({"kind": "tick"})
            snap = runtime.snapshot()
            for key in ("state", "turns", "last", "generation"):
                self.assertIn(key, snap)

    def test_send_uses_injected_transport(self):
        with tempfile.TemporaryDirectory() as temp:
            transport = LoopbackTransport()
            runtime = InteractionRuntime(make_loop(temp), state_dir=temp,
                                         clock=lambda: 1000.0, transport=transport)
            runtime.send({"command": "ping"})
            self.assertEqual(transport.sent[0]["command"], "ping")
            runtime.close()
            self.assertFalse(transport.is_connected())

    def test_subscribers_receive_turns(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = InteractionRuntime(make_loop(temp), state_dir=temp, clock=lambda: 1000.0)
            seen = []
            runtime.subscribe(lambda turn: seen.append(turn))
            runtime.handle({"kind": "tick"})
            self.assertEqual(len(seen), 1)
            self.assertIsInstance(seen[0], Turn)

    def test_checkpoint_and_memory_are_in_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = InteractionRuntime(make_loop(temp), state_dir=temp, clock=lambda: 1000.0)
            runtime.handle({"kind": "tick"})
            snap = runtime.snapshot()
            self.assertIn("memory", snap)
            self.assertIn("pending", snap)
            self.assertEqual(snap["pending"], [])
            self.assertEqual(snap["memory"]["counts"].get("episodic"), 1)

    def test_checkpointer_records_completed_turns(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = InteractionRuntime(make_loop(temp), state_dir=temp, clock=lambda: 1000.0)
            result = runtime.handle({"kind": "wake", "text": "你好"})
            self.assertEqual(runtime.checkpointer.phase(result["turn_id"]), "done")

    def test_resume_pending_replays_interrupted_turn(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = InteractionRuntime(make_loop(temp), state_dir=temp, clock=lambda: 1000.0)
            runtime.checkpointer.save(7, "request", {"event": {"kind": "wake", "text": "你好"}})
            runtime.checkpointer.save(7, "graph:orient", {"kind": "wake"})
            replayed = runtime.resume_pending()
            self.assertEqual(len(replayed), 1)
            self.assertEqual(replayed[0]["old_turn"], 7)
            deadline = time.time() + 2
            while (runtime.checkpointer.phase(7) != "done"
                   and time.time() < deadline):
                time.sleep(0.01)
            self.assertEqual(runtime.checkpointer.phase(7), "done")

    def test_turns_persist_across_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = InteractionRuntime(make_loop(temp), state_dir=temp, clock=lambda: 1000.0)
            runtime.handle({"kind": "tick"})
            again = InteractionRuntime(make_loop(temp), state_dir=temp, clock=lambda: 1000.0)
            self.assertEqual(len(again.snapshot()["turns"]), 1)


if __name__ == "__main__":
    unittest.main()
