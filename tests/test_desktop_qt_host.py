"""Native Python → Qt Quick round trip. Only the external qs CLI is substituted."""
from __future__ import annotations

import json
import os
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace

from aif.desktop.qtquick import QtQuickBackend
from aif.desktop.runtime import DesktopRuntime
from aif.platform_tools import execute_tool


@unittest.skipUnless(os.environ.get("CLAVIS_TEST_QT") == "1", "opt-in PySide6 test")
class NativeQuickTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QGuiApplication
        from PySide6.QtQml import QQmlApplicationEngine
        cls.app = QGuiApplication.instance() or QGuiApplication([])
        cls.engine = QQmlApplicationEngine()
        cls.engine.load(QUrl.fromLocalFile(str(Path(__file__).parent / "qtquick/Integration.qml")))
        cls.window = cls.engine.rootObjects()[0]
        cls.app.processEvents()

    @classmethod
    def tearDownClass(cls):
        cls.window.close()
        cls.app.processEvents()
        del cls.window, cls.engine

    def setUp(self):
        self.window.revoke()
        backend = QtQuickBackend(path="demo", run=self.dispatch_to_qml)
        self.services = SimpleNamespace(computer_config=lambda cfg: cfg,
                                        desktop=DesktopRuntime({"qtquick": backend}))

    def dispatch_to_qml(self, command, **kwargs):
        self.assertEqual(command[:-1], ["qs", "ipc", "-p", "demo", "call", "clavisAgent", "request"])
        reply = self.window.request(command[-1])
        self.app.processEvents()
        return subprocess.CompletedProcess(command, 0, reply.encode())

    def tool(self, name, **args):
        return execute_tool(self.services, name, args, {}, "native")

    def select(self, query):
        result = self.tool("desktop_ui_tree", backend="qtquick", target="settings", query=query)
        self.assertTrue(result["ok"], result)
        tree = result["output"]
        self.assertEqual(len(tree["nodes"]), 1)
        return {"node_id": tree["nodes"][0]["id"], "snapshot_id": tree["snapshot_id"]}

    def test_real_controls_and_readback(self):
        self.assertTrue(self.window.consent())
        for name, action, value in (("level", "set_value", 68), ("darkMode", "toggle", None),
                                    ("search", "set_text", "你好，Clavis"), ("search", "focus", None)):
            with self.subTest(action=action):
                params = self.select(name)
                if value is not None:
                    params["value"] = value
                reply = self.tool("desktop_ui_action", action=action, **params)
                self.assertTrue(reply["ok"], reply)
                self.assertIs(reply["output"]["verified"], True, reply)

    def test_consent_one_shot_click_and_privacy(self):
        reply = self.tool("desktop_ui_tree", backend="qtquick", target="settings")
        self.assertFalse(reply["output"]["writable"])
        self.assertNotIn("never-emit", json.dumps(reply))
        self.assertNotIn("private", json.dumps(reply))
        old = self.window.property("clicks")
        result = self.tool("desktop_ui_action", action="click", **self.select("apply"))
        self.assertEqual(result["code"], "forbidden")
        self.assertTrue(self.window.consent())
        params = self.select("apply")
        result = self.tool("desktop_ui_action", action="click", **params)
        self.assertTrue(result["output"]["dispatched"])
        self.assertIsNone(result["output"]["verified"])
        self.assertEqual(self.tool("desktop_ui_action", action="click", **params)["code"],
                         "stale_snapshot")
        self.assertEqual(self.window.property("clicks"), old + 1)
