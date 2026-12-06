from __future__ import annotations

import unittest

from aif.control import ControlContext, ControlDirective
from aif.control_risk import ControlRiskPolicy


class ControlRiskTests(unittest.TestCase):
    def setUp(self):
        self.policy = ControlRiskPolicy()

    def test_low_risk_tap_is_allowed(self):
        directive = ControlDirective("close", "点击 X", "tap", "X",
                                     confidence=0.9)
        result = self.policy.assess(directive, ControlContext())
        self.assertTrue(result.allowed)
        self.assertFalse(result.requires_confirmation)

    def test_destructive_text_requires_confirmation(self):
        directive = ControlDirective("delete", "删除账号", "tap", "删除",
                                     confidence=0.95)
        result = self.policy.assess(directive, ControlContext())
        self.assertTrue(result.requires_confirmation)
        self.assertFalse(result.allowed)

    def test_download_confirmation_requires_approval(self):
        directive = ControlDirective("confirm", "点击确定", "tap", "确定",
                                     confidence=0.95)
        context = ControlContext(app="game", ocr_text="非WIFI环境，是否下载资源？取消 确定")
        result = self.policy.assess(directive, context)
        self.assertFalse(result.allowed)
        self.assertTrue(result.requires_confirmation)
        self.assertIn("download", result.categories)

    def test_cancel_download_is_safe(self):
        directive = ControlDirective("cancel", "点击取消", "tap", "取消",
                                     confidence=0.95)
        context = ControlContext(app="game", ocr_text="是否下载资源？取消 确定")
        result = self.policy.assess(directive, context)
        self.assertTrue(result.allowed)
        self.assertFalse(result.requires_confirmation)

    def test_low_confidence_is_not_auto_allowed(self):
        directive = ControlDirective("tap", "点击未知", "tap", "",
                                     confidence=0.2)
        result = self.policy.assess(directive, ControlContext())
        self.assertFalse(result.allowed)
