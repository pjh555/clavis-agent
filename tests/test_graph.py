from __future__ import annotations

import unittest

from aif.interaction.graph import END, NodeResult, StateGraph


class StateGraphTests(unittest.TestCase):
    def test_conditional_routing(self):
        def start(state):
            return NodeResult("yes" if state["ok"] else "no")

        graph = StateGraph({
            "start": start,
            "yes": lambda s: NodeResult(END, data={"path": "yes"}),
            "no": lambda s: NodeResult(END, data={"path": "no"}),
        }, "start")
        result = graph.run({"ok": True})
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["state"]["path"], "yes")
        self.assertEqual([item["node"] for item in result["trace"]], ["start", "yes"])

    def test_wait_status(self):
        graph = StateGraph({"start": lambda s: NodeResult("__wait__", status="waiting")},
                           "start")
        result = graph.run({})
        self.assertEqual(result["status"], "waiting")

    def test_node_error_is_captured(self):
        def broken(state):
            raise RuntimeError("boom")

        graph = StateGraph({"start": broken}, "start")
        result = graph.run({})
        self.assertEqual(result["status"], "error")
        self.assertIn("boom", result["error"])

    def test_fork_runs_branches_and_merges_data(self):
        visited = []

        def start(s):
            return NodeResult("final", fork=("a", "b"))

        graph = StateGraph({
            "start": start,
            "a": lambda s: visited.append("a") or NodeResult(END, data={"a": 1}),
            "b": lambda s: visited.append("b") or NodeResult(END, data={"b": 2}),
            "final": lambda s: visited.append("final") or NodeResult(END, data={"done": True}),
        }, "start")
        result = graph.run({})
        self.assertEqual(visited, ["a", "b", "final"])
        self.assertTrue(result["state"]["done"])
        self.assertEqual(result["state"]["a"], 1)
        self.assertEqual(result["state"]["b"], 2)

    def test_resume_from_skips_earlier_nodes(self):
        visited = []
        graph = StateGraph({
            "a": lambda s: visited.append("a") or NodeResult("b"),
            "b": lambda s: visited.append("b") or NodeResult(END, data={"done": True}),
        }, "a")
        result = graph.run({"seed": 1}, resume_from="b")
        self.assertEqual(visited, ["b"])
        self.assertTrue(result["state"]["done"])

    def test_trace_is_reusable(self):
        trace = []
        graph = StateGraph({"start": lambda s: NodeResult(END)}, "start")
        graph.run({}, trace=trace)
        self.assertEqual(len(trace), 1)

    def test_checkpoint_uses_explicit_turn_id_and_serialized_state(self):
        saved = []

        class Checkpointer:
            def save(self, turn_id, phase, state):
                saved.append((turn_id, phase, state))

        graph = StateGraph({
            "orient": lambda state: NodeResult(END, data={"value": 2}),
        }, "orient")
        graph.run(
            {"turn_id": 999, "value": 1}, checkpointer=Checkpointer(),
            turn_id=42,
            checkpoint_state=lambda node, state: {"node": node,
                                                   "value": state["value"]})
        self.assertEqual(len(saved), 2)
        self.assertEqual(saved[0][0:2], (42, "graph:orient"))
        self.assertEqual(saved[0][2]["graph_progress"]["status"], "entered")
        self.assertEqual(saved[1][2]["graph_progress"], {
            "node": "orient", "status": "completed", "next": END})


if __name__ == "__main__":
    unittest.main()
