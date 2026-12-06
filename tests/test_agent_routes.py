from __future__ import annotations

import unittest

from aif.terminal.agent_routes import AgentRouteDependencies, route_table


def deps():
    return AgentRouteDependencies(
        chat=lambda *args, **kwargs: {"ok": True},
        config=lambda: {},
        execution_run=lambda domain, action, payload: {"ok": True},
        application=lambda: object(),
        subagents=lambda: object(),
        intent_suggester=lambda: object(),
        suggest_actions=lambda context: {"ok": True},
        resolve_app=lambda *args: object(),
        installed_apps=lambda: [],
        focused_window=lambda config: {},
        activity=lambda: type("A", (), {"summary": lambda self, hours: {"hours": hours},
                                        "timeline": lambda self, hours: {"hours": hours},
                                        "clear": lambda self: 1})(),
    )


class AgentRouteTests(unittest.TestCase):
    def test_route_table_covers_core_agent_endpoints(self):
        table = route_table(deps())
        for key in ("POST /v1/chat", "POST /v1/chat/stream",
                    "POST /v1/intent/act", "GET /v1/companion/state",
                    "GET /v1/activity/summary", "POST /v1/activity/clear"):
            self.assertIn(key, table)

    def test_chat_validation_and_activity_query(self):
        table = route_table(deps())
        status, payload = table["POST /v1/chat"]({})
        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])
        status, payload = table["GET /v1/activity/summary"]({"hours": "1"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["hours"], 1)


if __name__ == "__main__":
    unittest.main()
