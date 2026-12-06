from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.agents import AgentPluginLoader, agent_for, set_external

PLUGIN = '''
from aif.agents import AppAgent

class Agent(AppAgent):
    def __init__(self):
        super().__init__("custom_app", "other", ("自定义动作",), "温和", ("app_task",), "custom")
'''


class AgentPluginTests(unittest.TestCase):
    def tearDown(self):
        set_external({})

    def test_loads_plugin_from_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            plugin_dir = root / "custom_app"
            plugin_dir.mkdir()
            (plugin_dir / "agent.json").write_text(
                '{"key":"custom_app","module":"agent.py","class":"Agent",'
                '"category":"other","verbs":["自定义动作"],"tone":"温和"}', encoding="utf-8")
            (plugin_dir / "agent.py").write_text(PLUGIN, encoding="utf-8")
            loader = AgentPluginLoader([root])
            status = loader.reload()
            self.assertEqual(status["loaded"], ["custom_app"])
            self.assertEqual(agent_for({"key": "custom_app"}).key, "custom_app")

    def test_hot_reload_picks_up_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            loader = AgentPluginLoader([root])
            self.assertEqual(loader.reload()["loaded"], [])
            plugin_dir = root / "new_agent"
            plugin_dir.mkdir()
            (plugin_dir / "agent.json").write_text(
                '{"key":"new_agent","module":"agent.py","class":"Agent"}', encoding="utf-8")
            (plugin_dir / "agent.py").write_text(
                PLUGIN.replace("custom_app", "new_agent"), encoding="utf-8")
            self.assertEqual(loader.reload()["loaded"], ["new_agent"])


if __name__ == "__main__":
    unittest.main()
