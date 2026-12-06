from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.interaction.runtime import InteractionRuntime, Turn
from aif.interaction.turns import TurnStore
from aif.proactive import ActionDecision, CompositeObserver, Observation, ProactiveLoop


class _Observer:
    source = "window"

    def observe(self):
        return Observation(source="window", payload={"app": "x"}, urgency=0.1, ts=1.0)


def _loop(temp):
    return ProactiveLoop(
        observers=CompositeObserver([_Observer()]),
        orient=lambda obs, t, s: {"n": len(obs)},
        decide=lambda s, st: ActionDecision("speak", {"text": "hi"}, "test", 0.8),
        speak=lambda p: {"message": "hi", "expression": "cheer"},
        state_dir=Path(temp), clock=lambda: 1000.0)


class TurnStoreTests(unittest.TestCase):
    def test_upsert_and_next_id(self):
        with tempfile.TemporaryDirectory() as temp:
            store = TurnStore(Path(temp) / "aif.sqlite3")
            self.assertEqual(store.next_id(), 1)
            store.upsert([{"id": 1, "kind": "tick", "outcome": {"message": "a"},
                           "ts": 1.0},
                          {"id": 2, "kind": "tick", "outcome": {"message": "b"},
                           "ts": 2.0, "dedup_key": "k"}])
            rows = store.recent(5)
            self.assertEqual([row["id"] for row in rows], [1, 2])
            self.assertEqual(rows[1]["dedup_key"], "k")
            self.assertEqual(store.next_id(), 3)
            store.close()

    def test_last_spoken_skips_empty_ticks(self):
        with tempfile.TemporaryDirectory() as temp:
            store = TurnStore(Path(temp) / "aif.sqlite3")
            store.upsert([
                {"id": 1, "kind": "app_open", "ts": 1.0,
                 "outcome": {"message": "hello", "expression": "cheer"}},
                {"id": 2, "kind": "tick", "ts": 2.0, "outcome": {}},
                {"id": 3, "kind": "tick", "ts": 3.0, "outcome": {"message": ""}},
            ])
            row = store.last_spoken()
            self.assertEqual(row["id"], 1)
            self.assertEqual(row["outcome"]["message"], "hello")
            store.close()

    def test_runtime_persists_and_reloads_turns(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            store = TurnStore(path)
            runtime = InteractionRuntime(_loop(temp), state_dir=temp,
                                         clock=lambda: 1000.0, turn_store=store)
            runtime.handle({"kind": "tick"})
            self.assertEqual(runtime.snapshot()["last"]["message"], "hi")
            store.close()

            reopened = TurnStore(path)
            reloaded = InteractionRuntime(_loop(temp), state_dir=temp,
                                          clock=lambda: 1000.0, turn_store=reopened)
            snapshot = reloaded.snapshot()
            self.assertEqual(snapshot["last"]["message"], "hi")
            self.assertEqual(snapshot["last"]["expression"], "cheer")
            self.assertEqual(snapshot["generation"], 1)
            reopened.close()


if __name__ == "__main__":
    unittest.main()
