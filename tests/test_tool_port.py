from __future__ import annotations

import unittest

from aif.terminal.tool_port import (
    ToolPortDependencies, execute_tool, tool_specs,
)


class _Artifacts:
    def get(self, artifact_id, *, offset=0, limit=200_000):
        return {"artifact_id": artifact_id, "offset": offset} if artifact_id == "a1" else None

    def list(self, *, session_id="", limit=50):
        return [{"artifact_id": "a1", "session_id": session_id}]


def deps(enabled=True, platform=None):
    return ToolPortDependencies(
        catalog_specs=lambda services, config, sid: [{
            "type": "function", "function": {
                "name": "echo", "description": "e", "parameters": {}}}],
        catalog_services=lambda: object(),
        computer_config=lambda config: {"enabled": enabled},
        artifacts=lambda: _Artifacts(),
        platform_execute=platform or (lambda services, name, args, cfg, sid: {
            "ok": True, "output": {"name": name, "sid": sid}}),
        tool_services=lambda: object(),
    )


class ToolPortTests(unittest.TestCase):
    def test_specs_append_artifact_tools_only_when_enabled(self):
        names = {item["function"]["name"] for item in tool_specs(deps(), {})}
        self.assertEqual(names, {"echo", "read_artifact", "list_artifacts"})
        disabled = {item["function"]["name"] for item in tool_specs(
            deps(enabled=False), {})}
        self.assertEqual(disabled, {"echo"})

    def test_execute_dispatches_artifacts_and_platform_tools(self):
        read = execute_tool(deps(), "read_artifact",
                            {"artifact_id": "a1", "offset": 2}, {})
        self.assertEqual(read["output"]["offset"], 2)
        missing = execute_tool(deps(), "read_artifact",
                               {"artifact_id": "missing"}, {})
        self.assertFalse(missing["ok"])
        listed = execute_tool(deps(), "list_artifacts", {},
                              {}, session_id="s1")
        self.assertEqual(listed["output"][0]["session_id"], "s1")
        platform = execute_tool(deps(), "echo", {}, {}, session_id="s2")
        self.assertEqual(platform["output"], {"name": "echo", "sid": "s2"})


if __name__ == "__main__":
    unittest.main()
