from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from aif.proactive import (
    ActionDecision, CompositeObserver, Observation, ProactiveLoop, TriageEngine,
)
from aif.interaction.checkpoint import TurnCheckpointer
from aif.interaction.graph import NodeResult, StateGraph, WAIT


class FakeObserver:
    def __init__(self, source, payload, urgency=0.5):
        self.source = source
        self.payload = payload
        self.urgency = urgency

    def observe(self):
        return Observation(source=self.source, payload=self.payload,
                           urgency=self.urgency, ts=1000.0)


class ProactiveLoopTests(unittest.TestCase):
    def make(self, observers, **kwargs):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        orient = kwargs.pop("orient", lambda obs, triage, state: {"n": len(obs)})
        decide = kwargs.pop(
            "decide", lambda situation, state:
                ActionDecision("speak", {"text": "hi"}, "test", 0.8))
        loop = ProactiveLoop(
            observers=CompositeObserver(observers),
            orient=orient, decide=decide,
            speak=lambda payload: {"spoken": "hi"},
            state_dir=Path(temp.name), clock=lambda: 1000.0, **kwargs)
        self.addCleanup(loop.stop)
        return loop, temp

    def test_first_tick_runs_and_persists_state(self):
        loop, temp = self.make([FakeObserver("window", {"app": "wps"})])
        result = loop.tick()
        self.assertTrue(result["ran"])
        self.assertEqual(result["outcome"]["spoken"], "hi")
        self.assertTrue((Path(temp.name) / "loop-state.json").is_file())

    def test_second_tick_without_change_is_skipped(self):
        loop, _ = self.make([FakeObserver("window", {"app": "wps"})])
        loop.tick()
        second = loop.tick(now=1030.0)
        self.assertFalse(second["ran"])
        self.assertEqual(second["reason"], "nothing_changed")

    def test_critical_observation_forces_full_cycle(self):
        loop, _ = self.make([FakeObserver("user", {"text": "hello"}, urgency=1.0)])
        result = loop.tick()
        self.assertEqual(result["triage"]["mode"], "full")

    def test_skip_fast_speak_on_resume(self):
        calls = []

        def fast_speak(payload):
            calls.append(payload)
            return {"message": "x"}

        loop, _ = self.make([FakeObserver("user", {"text": "hi"}, urgency=1.0)],
                            fast_speak=fast_speak)
        loop.tick(force=True, resume_from="graph:decide", resume_state={},
                  skip_fast_speak=True)
        self.assertEqual(calls, [])
        loop.tick(force=True, resume_from="graph:decide", resume_state={},
                  skip_fast_speak=False)
        self.assertEqual(len(calls), 1)

    def test_stale_deep_result_does_not_refill_cache(self):
        from aif.proactive.loop import DeepResult, _DeepJob

        loop, _ = self.make([FakeObserver("window", {"app": "x"})])
        loop._deep_jobs[1] = _DeepJob(checkpointer=None, durable_ready=None,
                                      terminal_sink=None, epoch=1)
        loop._deep_epoch = 2
        result = DeepResult.build(turn_id=1, status="done", ts=1000.0,
                                  outcome={"message": "old"})
        loop._finalize_deep_result(result)
        self.assertIsNone(loop._deep_result)

    def test_stop_prevents_new_deep_work(self):
        loop, _ = self.make([FakeObserver("user", {"text": "hi"}, urgency=1.0)])
        self.assertTrue(loop.stop(timeout=0.1))
        loop.tick()
        self.assertTrue(loop._stop.is_set())
        self.assertIsNone(loop._deep_thread)

    def test_critical_event_ignores_stale_deep_cache(self):
        calls = []

        def fast_speak(payload):
            calls.append(payload)
            return {"message": "fresh"}

        loop, _ = self.make([FakeObserver("window", {"app": "wps"})],
                            fast_speak=fast_speak)
        loop._deep_result = {"ts": 900.0, "outcome": {"message": "stale"},
                             "decision": {}}
        result = loop.event("user", "hello")
        self.assertFalse(result.get("cached"))
        self.assertEqual(result["outcome"]["message"], "fresh")
        self.assertTrue(calls)

    def test_action_interval_suppresses_spam(self):
        calls = []

        def speak(payload):
            calls.append(payload)
            return {"spoken": "hi"}

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        loop = ProactiveLoop(
            observers=CompositeObserver([FakeObserver("window", {"app": "a"})]),
            orient=lambda obs, t, s: {},
            decide=lambda s, st: ActionDecision("speak"),
            speak=speak, state_dir=Path(temp.name),
            min_action_interval=60, clock=lambda: 1000.0)
        loop.tick()
        loop.tick(now=1010.0)
        self.assertEqual(len(calls), 1)

    def test_critical_event_forces_a_full_run(self):
        loop, _ = self.make([FakeObserver("window", {"app": "a"})])
        loop.tick()
        result = loop.event("user", "你好")
        self.assertTrue(result["ran"])
        self.assertEqual(result["triage"]["mode"], "full")

    def test_reflection_is_recorded(self):
        loop, _ = self.make([FakeObserver("window", {"app": "a"}, urgency=0.1)],
                            reflect=lambda situation, outcome: "remembered")
        result = loop.tick()
        self.assertIn("remembered", result["reflections"])

    def test_deep_graph_uses_turn_checkpoint_without_mutating_loop_state(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)

        def orient(observations, triage, state):
            # This mutation is confined to the worker's detached snapshot.
            state.interval = 999
            return {"count": len(observations)}

        loop = ProactiveLoop(
            observers=CompositeObserver([
                FakeObserver("user", {"text": "hi"}, urgency=1.0)]),
            orient=orient,
            decide=lambda situation, state: ActionDecision("speak", {"text": "hi"}),
            speak=lambda payload: {"spoken": "hi"},
            state_dir=Path(temp.name), clock=lambda: 1000.0)
        self.addCleanup(loop.stop)
        checkpoint = TurnCheckpointer(Path(temp.name) / "turns.sqlite3")
        durable = threading.Event()
        durable.set()
        result = loop.tick(checkpointer=checkpoint, turn_id=17,
                           durable_ready=durable)
        self.assertTrue(result["deep_started"])
        deadline = time.time() + 2
        while checkpoint.phase(17) != "done" and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(checkpoint.phase(17), "done")
        self.assertEqual(checkpoint.last_state(17)["graph_state"]["situation"],
                         {"count": 1})
        self.assertEqual(loop.snapshot_state()["interval"], 30.0)

    def test_durability_wait_does_not_block_the_writer(self):
        entered = threading.Event()
        loop, temp = self.make([FakeObserver("user", {"text": "hi"}, urgency=1.0)],
                               orient=lambda *_args: entered.set() or {})
        checkpoint = TurnCheckpointer(Path(temp.name) / "turns.sqlite3")
        durable = threading.Event()
        loop.tick(checkpointer=checkpoint, turn_id=21, durable_ready=durable)
        finished = threading.Event()
        thread = threading.Thread(target=lambda: (loop.tick(), finished.set()))
        thread.start()
        try:
            self.assertTrue(finished.wait(0.5))
            self.assertFalse(entered.is_set())
        finally:
            durable.set()
            thread.join(timeout=1)
        self.assertTrue(entered.wait(1))

    def test_full_turns_are_queued_while_deep_worker_is_busy(self):
        release = threading.Event()
        entered = threading.Event()
        calls = []

        def orient(observations, triage, state):
            calls.append(len(observations))
            entered.set()
            release.wait(1)
            return {"count": len(observations)}

        loop, _ = self.make(
            [FakeObserver("user", {"text": "hi"}, urgency=1.0)], orient=orient)
        first = loop.event("user", "one")
        self.assertTrue(entered.wait(0.5))
        second = loop.event("user", "two")
        release.set()
        deadline = time.time() + 2
        while len(calls) < 2 and time.time() < deadline:
            time.sleep(0.01)
        self.assertTrue(first["deep_started"])
        self.assertTrue(second["deep_started"])
        self.assertEqual(len(calls), 2)

    def test_waiting_graph_result_remains_pending(self):
        loop, temp = self.make([FakeObserver("user", {"text": "hi"}, urgency=1.0)])
        loop.graph = StateGraph({
            "orient": lambda _state: NodeResult(WAIT, status="waiting")}, "orient")
        checkpoint = TurnCheckpointer(Path(temp.name) / "turns.sqlite3")
        durable = threading.Event()
        durable.set()
        loop.tick(checkpointer=checkpoint, turn_id=22, durable_ready=durable)
        deadline = time.time() + 1
        while (checkpoint.last_state(22).get("graph_progress", {}).get("status")
               != "waiting" and time.time() < deadline):
            time.sleep(0.01)
        self.assertEqual(checkpoint.phase(22), "graph:orient")
        self.assertEqual(
            checkpoint.last_state(22)["graph_progress"]["status"], "waiting")

    def test_stop_is_idempotent(self):
        loop, _ = self.make([FakeObserver("window", {"app": "a"})])
        self.assertTrue(loop.stop(timeout=0.2))
        started = time.perf_counter()
        self.assertTrue(loop.stop(timeout=0.2))
        self.assertLess(time.perf_counter() - started, 0.1)


if __name__ == "__main__":
    unittest.main()
