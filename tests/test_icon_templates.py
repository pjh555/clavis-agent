from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np

from aif.terminal.icon_templates import IconTemplateStore


class IconTemplateTests(unittest.TestCase):
    def test_builtin_templates_are_created(self):
        with tempfile.TemporaryDirectory() as temp:
            store = IconTemplateStore(Path(temp))
            labels = {item.name.split("~", 1)[0] for item in store.path.glob("*~*.png")}
            self.assertIn("close", labels)
            self.assertIn("back", labels)

    def test_remembered_template_is_matched(self):
        with tempfile.TemporaryDirectory() as temp:
            store = IconTemplateStore(Path(temp))
            icon = np.zeros((80, 80), dtype=np.uint8)
            cv2.rectangle(icon, (20, 20), (60, 60), 255, -1)
            icon_path = Path(temp) / "icon.png"
            cv2.imwrite(str(icon_path), icon)
            store.remember("square", icon_path, center=(40, 40), half_size=24)

            screen = np.zeros((200, 300), dtype=np.uint8)
            screen[100:140, 180:220] = 255
            screen_path = Path(temp) / "screen.png"
            cv2.imwrite(str(screen_path), screen)
            found = store.candidates(screen_path, 300, 200, min_score=0.8)
            self.assertTrue(found)
            self.assertEqual(found[0]["label"], "square")
            self.assertAlmostEqual(found[0]["x"], 200, delta=8)
            self.assertAlmostEqual(found[0]["y"], 120, delta=8)


if __name__ == "__main__":
    unittest.main()
