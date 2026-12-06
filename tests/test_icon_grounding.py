from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np

from aif.terminal.icon_grounding import (find_close_icon, image_diff_ratio,
                                         image_is_blank)


class IconGroundingTests(unittest.TestCase):
    def test_finds_white_x_in_top_right(self):
        with tempfile.TemporaryDirectory() as temp:
            image = np.zeros((300, 400, 3), dtype=np.uint8)
            cv2.line(image, (300, 40), (320, 60), (255, 255, 255), 4)
            cv2.line(image, (320, 40), (300, 60), (255, 255, 255), 4)
            path = Path(temp) / "screen.png"
            cv2.imwrite(str(path), image)
            found = find_close_icon(path, 400, 300)
            self.assertIsNotNone(found)
            self.assertAlmostEqual(found["x"], 310, delta=4)
            self.assertAlmostEqual(found["y"], 50, delta=4)

    def test_image_diff_detects_changed_region(self):
        with tempfile.TemporaryDirectory() as temp:
            first = np.zeros((100, 200, 3), dtype=np.uint8)
            second = first.copy()
            second[40:60, 150:190] = 255
            before = Path(temp) / "before.png"
            after = Path(temp) / "after.png"
            cv2.imwrite(str(before), first)
            cv2.imwrite(str(after), second)
            self.assertGreater(image_diff_ratio(before, after), 0.01)
            self.assertGreater(image_diff_ratio(
                before, after, region=(0.7, 0.3, 1.0, 0.7)), 0.1)
            self.assertEqual(image_diff_ratio(before, before), 0.0)

    def test_blank_frame_is_detected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "blank.png"
            cv2.imwrite(str(path), np.zeros((100, 100, 3), dtype=np.uint8))
            self.assertTrue(image_is_blank(path))

    def test_missing_image_returns_none(self):
        self.assertIsNone(find_close_icon("/tmp/does-not-exist.png", 400, 300))
