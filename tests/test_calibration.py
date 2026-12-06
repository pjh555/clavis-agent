from __future__ import annotations

import unittest

import tempfile
from pathlib import Path

from aif.calibration import ConfidenceCalibrator


class CalibrationTests(unittest.TestCase):
    def test_source_prior_and_feedback(self):
        calibrator = ConfidenceCalibrator(weight=2)
        before = calibrator.calibrate("vision", 0.9)
        for _ in range(5):
            calibrator.observe("vision", success=False)
        after = calibrator.calibrate("vision", 0.9)
        self.assertGreater(before, after)
        self.assertIn("vision", calibrator.snapshot())

    def test_stats_persist_across_instances(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            first = ConfidenceCalibrator(path=path)
            first.observe("vision", success=False)
            second = ConfidenceCalibrator(path=path)
            self.assertIn("vision", second.snapshot())
            self.assertGreater(second.snapshot()["vision"]["failures"], 1)

    def test_known_sources_have_different_priors(self):
        calibrator = ConfidenceCalibrator()
        self.assertGreater(calibrator.calibrate("uia", 0.5),
                           calibrator.calibrate("vision", 0.5))
