from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.capability import AgentOS, AgentRegistry
from aif.events import EventStore
from aif.protocol import AgentDefinition, AgentLlmOverride
from aif.cognitive.engine import TurnRequest
from aif.terminal.agent_os_routes import (
    AgentOsRouteDependencies, register_agent_os_routes,
)
from aif.terminal.http_router import HttpRouter


class _Result:
    task_status = "succeeded"
    reply = "ok"
    session_id = "s"
    task = None
    usage = {}
    trace = []


class AgentOsTests(unittest.TestCase):
    def test_definition_round_trip_and_prompt(self):
        agent = AgentDefinition.from_dict({
            "id": "researcher", "name": "R",
            "tools_allowlist": ["web_search"],
            "llm": {"model_id": "m1", "provider": "p"},
            "capabilities": ["enable_sub_agent"],
            "system_prompt": "be precise",
        })
        self.assertEqual(agent.llm.model_id, "m1")
        self.assertTrue(agent.has("enable_sub_agent"))
        self.assertIn("be precise", agent.effective_system_prompt())
        self.assertEqual(AgentDefinition.from_dict(agent.to_dict()).id, "researcher")

    def test_store_registry_and_service(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            store = EventStore(path)
            registry = AgentRegistry(store)
            reviewer = registry.get("reviewer")
            self.assertIsNotNone(reviewer)
            self.assertTrue(reviewer.has("enable_call_as_tool"))
            created = registry.create({
                "id": "custom", "name": "Custom",
                "description": "test", "tools_allowlist": ["echo"],
            })
            self.assertEqual(created.id, "custom")
            self.assertEqual(store.get_agent_definition("custom").name, "Custom")
            self.assertIn("custom", {item.id for item in registry.list()})
            self.assertTrue(registry.set_enabled("custom", False).enabled is False)
            self.assertFalse(store.get_agent_definition("custom").enabled)
            self.assertTrue(registry.delete("custom"))
            self.assertIsNone(store.get_agent_definition("custom"))
            store.close()

    def test_executor_applies_agent_options(self):
        captured = {}
        def runner(request):
            captured["request"] = request
            return _Result()
        with tempfile.TemporaryDirectory() as temp:
            store = EventStore(Path(temp) / "aif.sqlite3")
            os_layer = AgentOS(store, runner)
            os_layer.create({
                "id": "custom", "name": "Custom",
                "tools_allowlist": ["echo"],
                "tools_denylist": ["run_shell"],
                "preload_tools": ["echo"],
                "max_iterations": 3,
                "system_prompt": "role",
                "llm": {"model_id": "model-x", "provider": "prov-x"},
            })
            os_layer.run("custom", TurnRequest(message="hi", session_id="s"))
            store.close()
        options = captured["request"].options
        self.assertEqual(options["tool_allowlist"], ["echo"])
        self.assertEqual(options["tool_denylist"], ["run_shell"])
        self.assertEqual(options["preload_tools"], ["echo"])
        self.assertEqual(options["max_steps"], 3)
        self.assertEqual(options["agent_system"], "role")
        self.assertEqual(options["model"], "model-x")
        self.assertEqual(options["prefer_provider"], "prov-x")

    def test_agent_os_routes_are_registered(self):
        router = HttpRouter()
        service = type("S", (), {"list": lambda self, **kwargs: []})()
        register_agent_os_routes(router, AgentOsRouteDependencies(
            service=lambda: service, runtime=lambda: None))
        routes = set(router.routes())
        self.assertIn(("GET", "/v1/agent-os/agents"), routes)
        self.assertIn(("POST", "/v1/agent-os/agents/{agent_id}/chat"), routes)


if __name__ == "__main__":
    unittest.main()
