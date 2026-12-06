from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.gui_benchmark import GuiCase, load_cases, run_case, run_suite, summarize


class GuiBenchmarkTests(unittest.TestCase):
    def test_unsafe_case_is_skipped_without_permission(self):
        case = GuiCase("x", "开始游戏")
        result = run_case(case, lambda _: {"ok": True, "status": "executed"})
        self.assertTrue(result.skipped)

    def test_success_and_summary(self):
        case = GuiCase("home", "回到桌面", safe=True, max_seconds=5)
        results = run_suite([case], lambda _: {"ok": True,
                                               "status": "executed",
                                               "steps": [{}]},
                            allow_actions=True)
        metrics = summarize(results)
        self.assertTrue(results[0].ok)
        self.assertEqual(metrics["success_rate"], 1.0)
        self.assertEqual(metrics["avg_steps"], 1.0)

    def test_load_scenarios(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "cases.json"
            path.write_text('{"cases":[{"id":"a","goal":"g"}]}')
            cases = load_cases(path)
            self.assertEqual(cases[0].id, "a")


if __name__ == "__main__":
    unittest.main()
