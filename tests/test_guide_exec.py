from __future__ import annotations

import unittest

from aif.surfaces.guide_exec import key_shortcut, locate_a11y, locate_block, type_text


class GuideExecTests(unittest.TestCase):
    def test_locate_block_scales_and_offsets(self):
        block = {"text": "设置", "x1": 10, "y1": 20, "x2": 30, "y2": 40}
        found = locate_block([block], "设置", prepared_size=(100, 100),
                             capture_size=(200, 200),
                             geometry={"x": 50, "y": 60})
        self.assertEqual((found.x, found.y), (90, 120))
        self.assertEqual(found.bounds, (70, 100, 110, 140))

    def test_locate_a11y_uses_screen_bounds(self):
        found = locate_a11y([{"name": "保存", "role": "push button",
                              "bounds": {"x": 10, "y": 20,
                                         "width": 80, "height": 40}}], "保存")
        self.assertEqual((found.x, found.y), (50, 40))
        self.assertEqual(found.bounds, (10, 20, 90, 60))

    def test_key_and_type_parsing(self):
        self.assertEqual(key_shortcut("按 Ctrl+L 打开地址栏"), ("l", ("ctrl",)))
        self.assertEqual(type_text("在搜索框输入 hello world"), "hello world")
        self.assertIsNone(key_shortcut("点击保存"))


if __name__ == "__main__":
    unittest.main()
