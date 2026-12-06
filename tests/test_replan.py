from __future__ import annotations

import unittest

from aif.planning import NodeKind, PlanNode, TaskPlan
from aif.planning.replan import ModelReplanner


class _Planner:
    def plan(self, goal, **kwargs):
        return TaskPlan("repair", goal, [
            PlanNode("r1", "search", capability="web_search"),
            PlanNode("r2", "read", capability="read_url"),
            PlanNode("bad", "write", capability="set_clipboard"),
        ])


class _SidePlanner:
    def plan(self, goal, **kwargs):
        return TaskPlan("repair", goal, [
            PlanNode("r1", "read", capability="read_url"),
            PlanNode("r2", "type", capability="type_text"),
            PlanNode("bad", "repeat", capability="set_clipboard"),
        ])


class _Run:
    plan = TaskPlan("p", "original", [
        PlanNode("a", "a", capability="list_windows")])


class ReplanTests(unittest.TestCase):
    def test_filters_unsafe_nodes_and_chains_dependencies(self):
        replanner = ModelReplanner(
            planner=_Planner(), provider=lambda: object(),
            tools=lambda: [
                {"type": "function", "function": {"name": "web_search"}},
                {"type": "function", "function": {"name": "read_url"}},
                {"type": "function", "function": {"name": "set_clipboard"}}])
        nodes = replanner(PlanNode("a", "a", capability="list_windows"),
                          "boom", _Run())
        self.assertEqual([node.capability for node in nodes],
                         ["web_search", "read_url"])
        self.assertEqual(nodes[1].depends_on, ("r1",))
        self.assertEqual(nodes[0].status.value, "pending")

    def test_pre_effect_side_effect_can_be_replanned(self):
        replanner = ModelReplanner(
            planner=_SidePlanner(), provider=lambda: object(),
            tools=lambda: [
                {"type": "function", "function": {"name": "read_url"}},
                {"type": "function", "function": {"name": "type_text"}}],
            allow_side_effects=True,
            side_effect_tools=("type_text",))
        nodes = replanner(
            PlanNode("a", "a", capability="set_clipboard"),
            "not executed: permission denied", _Run())
        self.assertEqual([node.capability for node in nodes],
                         ["read_url", "type_text"])
        self.assertTrue(nodes[1].metadata["replan_side_effect"])

    def test_uncertain_side_effect_is_not_replanned(self):
        replanner = ModelReplanner(
            planner=_Planner(), provider=lambda: object(),
            tools=lambda: [], allow_side_effects=True,
            side_effect_tools=("type_text",))
        self.assertIsNone(replanner(
            PlanNode("a", "a", capability="set_clipboard"),
            "timeout after dispatch", _Run()))

    def test_side_effecting_failed_node_is_not_replanned(self):
        replanner = ModelReplanner(
            planner=_Planner(), provider=lambda: object(),
            tools=lambda: [])
        self.assertIsNone(replanner(
            PlanNode("a", "a", capability="set_clipboard"), "boom", _Run()))


if __name__ == "__main__":
    unittest.main()
