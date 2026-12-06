from __future__ import annotations

import unittest

from aif.terminal.aif_routes import AifRouteDependencies, register_aif_routes
from aif.terminal.http_router import HttpRouter
from aif.terminal.system_routes import SystemRouteDependencies, register_system_routes


class TerminalRouteTests(unittest.TestCase):
    def setUp(self):
        self.router = HttpRouter()
        self.events = []
        register_system_routes(self.router, SystemRouteDependencies(
            health=lambda: {"ok": True, "app": "agent"},
            load_config=lambda: {"model": "one"},
            patch_config=lambda patch: {"model": patch.get("model", "one")},
        ))
        register_aif_routes(self.router, AifRouteDependencies(
            schema=lambda: {"version": "aip.v1"},
            status=lambda: {"state": "idle"},
            devices=lambda: [{"id": "device"}],
            tasks=lambda session: [{"session": session}],
            capabilities=lambda: {"ok": True, "names": ["read"]},
            metrics=lambda: {"turns": 2},
            handle_event=lambda event: self.events.append(dict(event)) or {"reply": "ok"},
            resume_task=lambda task_id, retry, approval: {
                "task": task_id, "status": "running", "retry": retry, "approval_id": approval},
            cancel_task=lambda task_id: task_id == "known",
            approvals=lambda: [{"id": "a1", "task_id": "known"}],
            approve=lambda task_id, approval: {"ok": True, "task_id": task_id,
                                               "approval_id": approval},
            reject=lambda task_id, approval: task_id == "known" and approval == "a1",
        ))

    def dispatch(self, method, target, body=None):
        return self.router.dispatch(method, target, {}, lambda: dict(body or {}))

    def test_config_patch_and_task_query_contracts(self):
        config = self.dispatch("POST", "/v1/config", {"model": "two"})
        tasks = self.dispatch("GET", "/v1/aif/tasks?session_id=session-1")

        self.assertEqual(config.body, {"model": "two"})
        self.assertEqual(tasks.body, {"ok": True, "tasks": [{"session": "session-1"}]})

    def test_aip_envelope_is_unwrapped(self):
        response = self.dispatch("POST", "/v1/aip/event", {
            "type": "event", "payload": {"event_id": "evt-1"}
        })

        self.assertEqual(response.body, {"reply": "ok"})
        self.assertEqual(self.events, [{"event_id": "evt-1"}])

    def test_task_actions_preserve_status_contract(self):
        resumed = self.dispatch("POST", "/v1/aif/tasks/known/resume?retry_uncertain=true",
                                {"approval_id": "test-approval"})
        cancelled = self.dispatch("POST", "/v1/aif/tasks/known/cancel")
        missing = self.dispatch("POST", "/v1/aif/tasks/known/unknown")

        self.assertEqual(resumed.body["status"], "running")
        self.assertEqual(resumed.body["approval_id"], "test-approval")
        self.assertTrue(resumed.body["retry"])
        self.assertEqual(cancelled.body, {"ok": True})
        self.assertEqual(missing.status, 404)

    def test_approval_list_and_actions(self):
        listed = self.dispatch("GET", "/v1/aif/approvals")
        approved = self.dispatch("POST", "/v1/aif/approvals/a1/approve",
                                 {"task_id": "known"})
        rejected = self.dispatch("POST", "/v1/aif/approvals/a1/reject",
                                 {"task_id": "known"})
        missing = self.dispatch("POST", "/v1/aif/approvals/a1/approve", {})
        self.assertEqual(listed.body["approvals"], [{"id": "a1", "task_id": "known"}])
        self.assertEqual(approved.body["approval_id"], "a1")
        self.assertTrue(rejected.body["ok"])
        self.assertEqual(missing.status, 400)


if __name__ == "__main__":
    unittest.main()
