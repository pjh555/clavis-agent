from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.cognitive.offline_rl import DQNPolicy, ReplayBuffer, Transition


class OfflineRLTests(unittest.TestCase):
    def test_replay_and_training(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            policy = DQNPolicy(path)
            state = (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8)
            next_state = (0.2, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8)
            for _ in range(20):
                policy.add_transition(Transition(state, "act", 1.0,
                                                 next_state, False))
            result = policy.train(epochs=3, batch_size=8)
            self.assertGreater(result["last"]["updates"], 0)
            self.assertGreaterEqual(result["last"]["batch"], 1)
            self.assertEqual(len(policy.buffer.items), 20)
            reloaded = DQNPolicy(path)
            self.assertEqual(reloaded.updates, policy.updates)

    def test_warm_start_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            policy = DQNPolicy(path)
            result = policy.warm_start()
            self.assertFalse(result["skipped"])
            self.assertGreater(policy.updates, 0)
            self.assertTrue(policy.warm_started)
            from aif.cognitive.deep_utility import features
            chat = policy.q_values(features(
                confidence=0.95, ambiguity=0.05, risk=0.05,
                actionable=False, chat=True, has_tools=True,
                risk_tolerance=0.5))
            self.assertEqual(max(chat, key=chat.get), "respond")
            action = policy.q_values(features(
                confidence=0.95, ambiguity=0.05, risk=0.25,
                actionable=True, chat=False, has_tools=True,
                risk_tolerance=0.5))
            self.assertEqual(max(action, key=action.get), "act")
            again = policy.warm_start()
            self.assertTrue(again["skipped"])
            reloaded = DQNPolicy(path)
            self.assertTrue(reloaded.warm_started)

    def test_legacy_state_is_retrained(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            DQNPolicy(path)
            from aif.sqlite_store import sqlite_connection
            with sqlite_connection(path) as db:
                db.execute(
                    "INSERT OR REPLACE INTO rl_state(key,value,updated_ts) "
                    "VALUES('warm_started','true',0)")
                db.execute(
                    "INSERT OR REPLACE INTO rl_state(key,value,updated_ts) "
                    "VALUES('updates','999',0)")
            policy = DQNPolicy(path)
            self.assertFalse(policy.warm_started)
            self.assertEqual(policy.updates, 0)
            result = policy.warm_start()
            self.assertFalse(result["skipped"])

    def test_buffer_capacity(self):
        buffer = ReplayBuffer(capacity=16)
        for index in range(20):
            buffer.add(Transition((float(index),), "act", 0.0, (0.0,), True))
        self.assertEqual(len(buffer.items), 16)


if __name__ == "__main__":
    unittest.main()
