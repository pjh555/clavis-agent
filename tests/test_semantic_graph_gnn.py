from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.semantic_graph import (
    GNNResolver, SemanticGraphLearner, build_resolution_graph,
)


class _Candidate:
    def __init__(self, goal: str, score: float, success: int = 1,
                 failure: int = 0):
        self.goal = goal
        self.score = score
        self.success_count = success
        self.failure_count = failure


class GNNResolverTests(unittest.TestCase):
    def test_message_passing_resolves_candidates(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            learner = SemanticGraphLearner(path)
            learner.observe("goal", "plan:0", "supports", success=True)
            resolver = GNNResolver(path)
            graph = build_resolution_graph(
                "open settings", [_Candidate("open settings", 0.9),
                                  _Candidate("something else", 0.1)],
                None, {}, learner)
            resolution = graph.resolve(
                "goal", candidates=["plan:0", "plan:1"], resolver=resolver)
            self.assertEqual(resolution.resolver, "gnn-attention")
            self.assertIn(resolution.winner, ("plan:0", "plan:1"))
            self.assertAlmostEqual(sum(resolution.scores.values()), 1.0,
                                   places=6)
            snapshot = resolver.snapshot()
            self.assertEqual(snapshot["resolver"], "gnn-attention")
            self.assertEqual(snapshot["layers"], 3)
            self.assertTrue(snapshot["attention"])

    def test_outcome_updates_head_and_persists(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            resolver = GNNResolver(path)
            graph = build_resolution_graph(
                "open settings", [_Candidate("open settings", 0.8),
                                  _Candidate("something else", 0.2)],
                None, {}, None)
            resolution = graph.resolve(
                "goal", candidates=["plan:0", "plan:1"], resolver=resolver)
            before = resolver.w_head.copy()
            result = resolver.observe("goal", resolution.winner, success=True)
            self.assertTrue(result["updated"])
            self.assertGreater(resolver.updates, 0)
            self.assertFalse((resolver.w_head == before).all())
            reloaded = GNNResolver(path)
            self.assertEqual(reloaded.updates, resolver.updates)
            self.assertEqual(reloaded.cached_candidates("goal"), [])

    def test_failed_outcome_pushes_away(self):
        with tempfile.TemporaryDirectory() as temp:
            resolver = GNNResolver(Path(temp) / "aif.sqlite3")
            graph = build_resolution_graph(
                "open settings", [_Candidate("open settings", 0.8)],
                None, {}, None)
            resolution = graph.resolve(
                "goal", candidates=["plan:0"], resolver=resolver)
            result = resolver.observe("goal", resolution.winner, success=False)
            self.assertTrue(result["updated"])
            self.assertLess(result["error"], 0.0)


if __name__ == "__main__":
    unittest.main()
