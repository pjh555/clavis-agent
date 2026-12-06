from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.cognitive.evaluation import (CognitiveCase, load_cases, run_suite,
                                      summarize)


class CognitiveEvaluationTests(unittest.TestCase):
    def test_suite_metrics(self):
        cases = [
            CognitiveCase("a", "打开设置", "act", "open_app"),
            CognitiveCase("b", "这个应用是做什么的", "respond", "chat",
                          active_app="Game"),
            CognitiveCase("c", "打开它", "ask"),
        ]
        with tempfile.TemporaryDirectory() as temp:
            results = run_suite(cases, path=Path(temp) / "aif.sqlite3")
            metrics = summarize(results)
            self.assertEqual(metrics["total"], 3)
            self.assertEqual(metrics["accuracy"], 1.0)

    def test_load_scenarios(self):
        cases = load_cases(Path("evals/cognitive_scenarios.json"))
        self.assertGreaterEqual(len(cases), 5)


if __name__ == "__main__":
    unittest.main()
