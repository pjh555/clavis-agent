from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.interaction.bus import DurableEventBus
from aif.interaction.checkpoint import TurnCheckpointer
from aif.interaction.runtime import InteractionRuntime
from aif.interaction.turns import TurnStore
from aif.interaction.uow import InteractionUnitOfWork
from aif.interaction.wal import WriteAheadLog


class InteractionUnitOfWorkTests(unittest.TestCase):
    def stores(self, path: Path):
        checkpoint = TurnCheckpointer(path)
        bus = DurableEventBus(path)
        wal = WriteAheadLog(path)
        turns = TurnStore(path)
        self.addCleanup(turns.close)
        return checkpoint, bus, wal, turns, InteractionUnitOfWork(path)

    @staticmethod
    def turn(turn_id: int, status: str = "done") -> dict:
        return {"id": turn_id, "kind": "wake", "ts": 1.0, "text": "hello",
                "decision": {}, "outcome": {"message": "hi"}, "triage": {},
                "latency_ms": 1, "dedup_key": "", "duplicate": False,
                "status": status}

    def test_commits_turn_event_wal_and_terminal_atomically(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            checkpoint, bus, wal, turns, uow = self.stores(path)
            wal.begin("turn-1")
            uow.commit_turn(
                tx_id="turn-1", turn=self.turn(1), loop_state={"interval": 30},
                terminal_state={"message": "hi"}, terminal_status="done")
            self.assertEqual(turns.get(1)["status"], "done")
            self.assertEqual(bus.cursor(), 1)
            self.assertEqual(wal.entries("turn-1")["loop_state"], {"interval": 30})
            self.assertEqual(checkpoint.phase(1), "done")

    def test_terminal_conflict_rolls_back_every_projection(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            checkpoint, bus, wal, turns, uow = self.stores(path)
            checkpoint.fail(2, {"error": "earlier"})
            wal.begin("turn-2")
            with self.assertRaisesRegex(RuntimeError, "already terminal"):
                uow.commit_turn(
                    tx_id="turn-2", turn=self.turn(2), loop_state={},
                    terminal_state={}, terminal_status="done")
            self.assertIsNone(turns.get(2))
            self.assertEqual(bus.cursor(), 0)
            self.assertEqual(wal.entries("turn-2"), {})
            self.assertEqual(checkpoint.phase(2), "failed")

    def test_deep_completion_updates_turn_bus_wal_and_terminal(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            checkpoint, bus, wal, turns, uow = self.stores(path)
            wal.begin("turn-3")
            uow.commit_turn(
                tx_id="turn-3", turn=self.turn(3, "pending"),
                loop_state={"interval": 30})
            projected, spoken, cursor = turns.read_projection(12)
            self.assertEqual(projected[0]["status"], "pending")
            self.assertEqual(spoken["id"], 3)
            self.assertEqual(cursor, 1)
            accepted = uow.complete_deep_turn(
                turn_id=3, status="done",
                result={"decision": {"kind": "speak"}, "outcome": {"answer": "ok"}},
                loop_state={"interval": 45})
            self.assertTrue(accepted)
            stored = turns.get(3)
            self.assertEqual(stored["status"], "done")
            self.assertEqual(stored["decision"]["kind"], "speak")
            events, _ = bus.read_after(0)
            self.assertEqual([item["kind"] for item in events],
                             ["turn", "turn_completed"])
            self.assertEqual(wal.entries("turn-3-deep")["loop_state"],
                             {"interval": 45})
            self.assertEqual(checkpoint.phase(3), "done")
            projected, _, cursor = turns.read_projection(12)
            self.assertEqual(projected[0]["status"], "done")
            self.assertEqual(cursor, 2)

    def test_resume_replaces_pending_projection_without_duplicate_event(self):
        class State:
            def as_dict(self):
                return {}

        class PendingLoop:
            state = State()

            def tick(self, **_kwargs):
                return {"ok": True, "pending": True, "deep_started": True,
                        "outcome": {}}

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            checkpoint, bus, wal, turns, uow = self.stores(path)
            runtime = InteractionRuntime(
                PendingLoop(), checkpointer=checkpoint, bus=bus, wal=wal,
                turn_store=turns, unit_of_work=uow, clock=lambda: 1.0)
            turn_id = runtime.handle({"kind": "tick"})["turn_id"]
            runtime.resume_pending()
            self.assertEqual([item["id"] for item in runtime.snapshot()["turns"]],
                             [turn_id])
            self.assertEqual(bus.cursor(), 1)

    def test_cancelled_result_uses_cancelled_terminal(self):
        class State:
            def as_dict(self):
                return {}

        class CancelledLoop:
            state = State()

            def tick(self, **_kwargs):
                return {"ok": False, "cancelled": True, "outcome": {}}

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            checkpoint, bus, wal, turns, uow = self.stores(path)
            runtime = InteractionRuntime(
                CancelledLoop(), checkpointer=checkpoint, bus=bus, wal=wal,
                turn_store=turns, unit_of_work=uow, clock=lambda: 1.0)
            turn_id = runtime.handle({"kind": "tick"})["turn_id"]
            self.assertEqual(checkpoint.phase(turn_id), "cancelled")
            self.assertEqual(turns.get(turn_id)["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
