from __future__ import annotations

import unittest

from aif.semantic_graph import GraphNode, SemanticGraph, build_resolution_graph


class SemanticGraphTests(unittest.TestCase):
    def test_pagerank_prefers_supported_node(self):
        graph = SemanticGraph()
        for node in (GraphNode("goal", "goal", "g"),
                     GraphNode("a", "plan", "a", 0.5),
                     GraphNode("b", "plan", "b", 0.5)):
            graph.add_node(node)
        graph.add_edge("goal", "a", "supports", 0.2)
        graph.add_edge("goal", "b", "supports", 1.0)
        result = graph.resolve("goal", candidates=["a", "b"])
        self.assertEqual(result.winner, "b")

    def test_preference_boost(self):
        class Plan:
            def __init__(self, goal, score):
                self.goal = goal
                self.score = score
                self.success_count = 1
                self.failure_count = 0
        graph = build_resolution_graph(
            "browser", [Plan("Firefox browser", 0.4),
                        Plan("Chrome browser", 0.5)],
            None, {"browser": "Firefox"})
        result = graph.resolve("goal", candidates=["plan:0", "plan:1"])
        self.assertEqual(result.winner, "plan:0")


if __name__ == "__main__":
    unittest.main()
