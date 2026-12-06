from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.agents import ExperienceMiner, Trajectory, TrajectoryStore


class ExperienceTests(unittest.TestCase):
    def test_trajectory_roundtrip(self):
        with tempfile.TemporaryDirectory() as temp:
            store = TrajectoryStore(Path(temp) / "aif.sqlite3")
            store.append(Trajectory("t1", "gaming", "开一局",
                                    [{"action": "app_task"}],
                                    {"status": "succeeded"}, 100.0))
            rows = store.recent(5)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].record_id, "t1")
            self.assertEqual(rows[0].steps[0]["action"], "app_task")
            store.close()

    def test_miner_derives_rules_with_sources(self):
        miner = ExperienceMiner()
        rules = miner.mine([
            Trajectory("t1", "gaming", "g1", [{"action": "app_task"}],
                       {"status": "succeeded"}),
            Trajectory("t2", "gaming", "g2", [{"action": "app_task"}],
                       {"status": "succeeded"}),
        ])
        self.assertEqual(len(rules), 1)
        self.assertIn("app_task", rules[0]["value"])
        self.assertIn("t1", rules[0]["sources"])
        self.assertIn("2/2", rules[0]["value"])

    def test_miner_ignores_empty_trajectories(self):
        self.assertEqual(ExperienceMiner().mine([Trajectory("t1")]), [])


if __name__ == "__main__":
    unittest.main()
