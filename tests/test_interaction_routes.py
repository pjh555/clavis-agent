from __future__ import annotations

import unittest

from aif.terminal.http_router import HttpRouter
from aif.terminal.interaction_routes import (
    InteractionRouteDependencies, register_interaction_routes,
)


def deps():
    return InteractionRouteDependencies(
        snapshot=lambda: {"ok": True, "generation": 3},
        replay=lambda turn_id: {"ok": True, "turn_id": turn_id},
        metrics=lambda: {"ok": True, "metrics": {}},
        agents=lambda: {"ok": True, "loaded": []},
        reload_agents=lambda: {"loaded": []},
        handle_event=lambda event: {"ok": True, "kind": event.get("kind")},
        resume=lambda: [],
        memory_recall=lambda q, tier, limit: [{"value": q, "limit": limit}],
        verified_state=lambda task_id: {"ok": True, "task_id": task_id},
    )


class InteractionRouteTests(unittest.TestCase):
    def setUp(self):
        self.router = HttpRouter()
        register_interaction_routes(self.router, deps())

    def test_verified_state_route(self):
        response = self.router.dispatch(
            "GET", "/v1/intent/verified-state?task_id=t1", {}, lambda: {})
        self.assertEqual(response.body["task_id"], "t1")

    def test_snapshot_route(self):
        response = self.router.dispatch("GET", "/v1/interaction/snapshot", {}, lambda: {})
        self.assertEqual(response.body["generation"], 3)

    def test_replay_parses_turn_id(self):
        response = self.router.dispatch("GET", "/v1/interaction/replay?turn_id=7", {}, lambda: {})
        self.assertEqual(response.body["turn_id"], 7)

    def test_event_route_uses_body(self):
        response = self.router.dispatch("POST", "/v1/interaction/event", {},
                                        lambda: {"kind": "wake", "text": "hi"})
        self.assertEqual(response.body["kind"], "wake")

    def test_loop_compat_routes(self):
        self.assertIsNotNone(self.router.dispatch("GET", "/v1/loop/state", {}, lambda: {}))
        self.assertIsNotNone(self.router.dispatch("POST", "/v1/loop/tick", {}, lambda: {}))

    def test_resume_reports_failures(self):
        router = HttpRouter()
        failing = deps()
        failing.resume = lambda: [
            {"old_turn": 1, "new_turn": 1},
            {"old_turn": 2, "new_turn": 2, "error": "boom"}]
        register_interaction_routes(router, failing)
        response = router.dispatch("POST", "/v1/interaction/resume", {}, lambda: {})
        self.assertFalse(response.body["ok"])
        self.assertEqual(response.body["failed"], 1)

    def test_memory_recall_route(self):
        response = self.router.dispatch("POST", "/v1/memory/recall", {},
                                        lambda: {"query": "音乐", "limit": 2})
        self.assertEqual(response.body["items"][0]["limit"], 2)


if __name__ == "__main__":
    unittest.main()
