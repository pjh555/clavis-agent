from __future__ import annotations

import unittest

from aif.surfaces.action_loop import Step, run


class ActionLoopTests(unittest.TestCase):
    def test_steps_are_executed_with_observation(self):
        calls = []

        def execute(tool, args):
            calls.append((tool, args))
            return {"ok": True, "items": [{"url": "https://example.com"}]}

        seen = []

        def observe():
            seen.append(True)
            return {"source": "a11y", "text": "frame: Chrome"}

        result = run([
            Step("web_search", {"query": "x"}, label="搜索"),
            Step("open_url", {"url": "https://example.com"}, label="打开"),
        ], execute=execute, observe=observe)

        self.assertTrue(result["ok"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(seen), 2)
        self.assertTrue(all(item["verified"] for item in result["steps"]))

    def test_retry_observation_without_repeating_action(self):
        attempts = []

        def execute(tool, args):
            attempts.append(len(attempts))
            return {"ok": True, "output": "ready"}

        observations = iter([{}, {"state": "ready"}])
        result = run([Step("app_task", {"goal": "x"}, verify="ready")],
                     execute=execute, observe=lambda: next(observations), retries=1)
        self.assertTrue(result["ok"])
        self.assertEqual(len(attempts), 1)

    def test_failed_step_stops_the_plan(self):
        def execute(tool, args):
            return {"ok": False, "error": "denied"}

        result = run([Step("a", {}), Step("b", {})], execute=execute,
                     observe=lambda: {}, retries=1)
        self.assertFalse(result["ok"])
        self.assertEqual(len(result["steps"]), 1)

    def test_on_step_hook(self):
        hooks = []
        run([Step("a", {})], execute=lambda t, a: {"ok": True},
            on_step=lambda step, outcome: hooks.append(outcome["verified"]))
        self.assertEqual(hooks, [True])


if __name__ == "__main__":
    unittest.main()
