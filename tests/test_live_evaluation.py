from __future__ import annotations

import unittest

from aif.cognitive.live_evaluation import LiveCase, run_suite, summarize


class LiveEvaluationTests(unittest.TestCase):
    def test_live_checks_tools_and_latency(self):
        case = LiveCase("x", "read clipboard", expected_status="succeeded",
                        allowed_tools=("get_clipboard",), max_seconds=5)
        results = run_suite([case], lambda prompt: {
            "task_status": "succeeded", "reply": "ok",
            "trace": [{"name": "get_clipboard"}]})
        self.assertTrue(results[0].ok)
        self.assertEqual(summarize(results)["success_rate"], 1.0)

    def test_unexpected_tool_fails(self):
        case = LiveCase("x", "x", allowed_tools=("get_clipboard",))
        results = run_suite([case], lambda prompt: {
            "task_status": "succeeded", "trace": [{"name": "run_shell"}]})
        self.assertFalse(results[0].ok)


if __name__ == "__main__":
    unittest.main()
