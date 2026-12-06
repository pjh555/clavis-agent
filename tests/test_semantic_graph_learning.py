from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.semantic_graph import SemanticGraphLearner, build_resolution_graph


class SemanticGraphLearningTests(unittest.TestCase):
    def test_edge_weight_changes_with_outcome(self):
        with tempfile.TemporaryDirectory() as temp:
            learner = SemanticGraphLearner(Path(temp) / "aif.sqlite3")
            before = learner.weight("goal", "plan:0", "supports", 0.5)
            learner.observe("goal", "plan:0", "supports", success=True)
            after = learner.weight("goal", "plan:0", "supports", 0.5)
            self.assertGreater(after, before)

    def test_feature_weights_learn(self):
        with tempfile.TemporaryDirectory() as temp:
            learner = SemanticGraphLearner(Path(temp) / "aif.sqlite3")
            features = {"candidate_score": 0.9, "goal_overlap": 0.8,
                        "success_rate": 0.9}
            before = learner.score("supports", features)
            for _ in range(8):
                learner.observe_features("supports", features, success=True)
            after = learner.score("supports", features)
            self.assertGreater(after, before)

    def test_builder_uses_learned_weight(self):
        with tempfile.TemporaryDirectory() as temp:
            learner = SemanticGraphLearner(Path(temp) / "aif.sqlite3")
            learner.observe("goal", "plan:0", "supports", success=True)
            class P:
                goal = "x"
                score = 0.1
                success_count = 1
                failure_count = 0
            graph = build_resolution_graph("x", [P()], None, {}, learner)
            weights = [edge.weight for edge in graph.edges
                       if edge.source == "goal" and edge.target == "plan:0"]
            self.assertTrue(weights and weights[0] > 0.1)


if __name__ == "__main__":
    unittest.main()
