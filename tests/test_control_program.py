from __future__ import annotations

import unittest

from aif.control import ControlContext
from aif.control_program import ControlProgramBuilder
from aif.grounding import GroundedElement


def element(text, center=(100, 200), confidence=0.9):
    return GroundedElement("e" + text, "button", text, (0, 0, 20, 20),
                           center, confidence, "ocr", True)


class ControlProgramTests(unittest.TestCase):
    def test_start_closes_blocker_then_taps_target(self):
        blocked = ControlContext(app="game", ocr_text="公告 取消",
                                 elements=(element("取消"),))
        program = ControlProgramBuilder.build("开始游戏", blocked)
        branch = program.decide(blocked)
        self.assertEqual(branch.outcome, "execute")
        self.assertEqual(branch.directive.id, "clear_blocker")
        lobby = ControlContext(app="game", ocr_text="大厅",
                               elements=(element("开始游戏"),))
        branch = program.decide(lobby)
        self.assertEqual(branch.directive.id, "start")
        self.assertEqual(branch.directive.target, "开始游戏")

    def test_download_prompt_requires_approval(self):
        context = ControlContext(
            app="game", ocr_text="当前处于非WIFI环境，是否立即下载？取消 确定",
            elements=(element("取消"), element("确定")))
        program = ControlProgramBuilder.build("开始游戏", context)
        branch = program.decide(context)
        self.assertEqual(branch.outcome, "approval")

    def test_duplicate_targets_require_clarification(self):
        context = ControlContext(app="settings",
                                 elements=(element("确定", (100, 200)),
                                           element("确定", (100, 500))))
        program = ControlProgramBuilder.build("关闭公告", context)
        branch = program.decide(context)
        self.assertEqual(branch.outcome, "clarify")
        self.assertEqual(branch.candidates, ("确定", "确定"))

    def test_close_without_dialog_is_done(self):
        context = ControlContext(app="game", ocr_text="大厅")
        program = ControlProgramBuilder.build("关闭公告", context)
        self.assertEqual(program.decide(context).outcome, "done")

    def test_after_start_blocker_requests_approval(self):
        context = ControlContext(app="game", ocr_text="下载 取消 确定",
                                 elements=(element("取消"), element("确定")))
        program = ControlProgramBuilder.build("开始游戏", context)
        branch = program.decide(context, history=[element("开始游戏")])
        self.assertEqual(branch.outcome, "approval")


if __name__ == "__main__":
    unittest.main()
