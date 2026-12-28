from __future__ import annotations

import http.client
import importlib.util
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from aif.terminal.contracts import QML_FIELDS, SCHEMAS, validate_response
from aif.terminal.http_router import json_response

_DAEMON = Path(__file__).resolve().parents[1] / "clavis-agentd.py"

_KEY_ROUTES = {
    ("POST", "/v1/chat"),
    ("POST", "/v1/intent/act"),
    ("POST", "/v1/companion/app-open"),
    ("POST", "/v1/companion/execute"),
    ("GET", "/v1/aif/tasks"),
    ("GET", "/v1/aif/capabilities"),
    ("GET", "/v1/interaction/wait"),
    ("GET", "/v1/companion/state"),
}


def _load_daemon():
    loader = importlib.util.spec_from_file_location("_contract_agentd", _DAEMON)
    if loader is None or loader.loader is None:
        raise RuntimeError("cannot load daemon")
    module = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(module)
    return module


class HttpContractTests(unittest.TestCase):
    def test_service_ownership_is_lazy_and_shared_between_consumers(self):
        daemon = _load_daemon()
        runtime = daemon._AGENT_RUNTIME
        self.addCleanup(runtime.close)
        daemon.build_api_router()
        self.assertIsNone(runtime.peek("voice"))
        self.assertIsNone(runtime.peek("mcp"))
        tools = daemon._tool_services()
        catalog = daemon._tool_catalog_services()
        self.assertIs(daemon._tool_services(), tools)
        self.assertIs(daemon._tool_catalog_services(), catalog)
        self.assertIs(tools.desktop, daemon._desktop_runtime())
        self.assertIs(tools.mcp_call.__self__, runtime.peek("mcp"))
        self.assertIs(catalog.mcp_all_tools.__self__, runtime.peek("mcp"))
        self.assertIsNone(runtime.peek("android"))
        self.assertIsNone(runtime.peek("artifacts"))
        daemon._caption_service()
        self.assertTrue(daemon._stop_daemon_workers())
        self.assertIsNone(runtime.peek("voice"))

    def test_planning_receives_actual_android_nodes(self):
        daemon = _load_daemon()
        perception = daemon._TerminalPerception()
        daemon.android_operator_services = Mock()
        daemon.load_config = Mock(return_value={})
        node = {"text": "Apply", "clickable": True}
        with patch.object(daemon._android_ops, "_android_ui_nodes",
                          side_effect=[({"nodes": [node, None]}, {"ok": True}),
                                       (None, {"ok": False})]):
            self.assertEqual(perception.android_nodes(), [node])
            self.assertEqual(perception.android_nodes(), [])

    def test_environment_samples_once_and_respects_revocation(self):
        daemon = _load_daemon()
        focused = {"id": 8, "title": "Snapshot 8", "is_focused": True, "app_id": "foo"}
        daemon._niri_json = Mock(return_value={"ok": True, "output": json.dumps([focused])})
        daemon._audio_devices = Mock(return_value={"sinks": []})
        daemon.installed_apps = Mock(return_value=[])
        daemon.activity_recorder = Mock()
        daemon.activity_recorder().summary.return_value = {}
        daemon.knowledge = Mock()
        daemon.knowledge().profile.return_value = {}
        daemon.application = Mock()
        daemon.application().perception_for_window.return_value.functions = []
        daemon.android_operator_services = Mock()
        daemon.android_operator_services().android_serial.return_value = ""
        cfg = {"computer_control": {}}
        snapshot = daemon._environment_snapshot(cfg)
        self.assertEqual(snapshot["active_window"], "Snapshot 8")
        self.assertIn("Snapshot 8", snapshot["prompt"])
        self.assertEqual(daemon._environment_snapshot(cfg), snapshot)
        cfg["computer_control"]["enabled"] = False
        revoked = daemon._environment_snapshot(cfg)
        self.assertNotIn("Snapshot 8", revoked["prompt"])
        self.assertFalse(revoked["windows"])
        self.assertFalse(revoked["active_app"])
        daemon._niri_json.assert_called_once()
        daemon._audio_devices.assert_called_once()
        daemon.installed_apps.assert_called_once()
        daemon.android_operator_services().android_serial.assert_called_once()

    def test_shutdown_sees_instances_created_by_http_routes(self):
        daemon = _load_daemon()
        voice = Mock(spec=["wake_state", "stop_and_wait"])
        mcp = Mock(spec=["tools_payload", "close"])
        voice.wake_state = {"active": False}
        mcp.tools_payload.return_value = []
        daemon._AGENT_RUNTIME.register("voice", lambda: voice)
        daemon._AGENT_RUNTIME.register("mcp", lambda: mcp)
        router = daemon.build_api_router()
        self.assertEqual(router.dispatch("GET", "/v1/wake/state", {}, dict).status, 200)
        self.assertEqual(router.dispatch("GET", "/v1/mcp/tools", {}, dict).status, 200)
        self.assertTrue(daemon._finish_daemon_shutdown(Mock()))
        voice.stop_and_wait.assert_called_once()
        mcp.close.assert_called_once()

    def test_companion_execute_rejects_client_tool_parameters(self):
        daemon = _load_daemon()
        core = Mock()
        daemon.execution_core = lambda: core
        router = daemon.build_api_router()
        key = ("POST", "/v1/companion/execute")
        response = router.dispatch(*key, {}, lambda: {
            "turn_id": 9, "command_id": "focus:2", "arguments": {"id": 3}})
        self.assertEqual(response.status, 400)
        self.assertEqual(validate_response(key, response.status, response.body), [])
        core.run.assert_not_called()

        body = {"turn_id": 9, "command_id": "focus:2", "language": "en_US"}
        core.run.return_value = {"ok": False, "status": "context_changed"}
        response = router.dispatch(*key, {}, lambda: body)
        self.assertEqual(response.status, 409)
        self.assertEqual(validate_response(key, response.status, response.body), [])
        core.run.assert_called_once_with("command", "companion", body)

    def test_review_attachment_preview_uses_metadata_without_document_parser(self):
        daemon = _load_daemon()
        daemon._parse_document = Mock(side_effect=AssertionError("draft read document"))
        with tempfile.TemporaryDirectory() as directory:
            attachment = Path(directory) / "invoice.pdf"
            attachment.write_bytes(b"fixture")
            metadata = daemon._prepare_attachments(
                [{"path": str(attachment)}], {"documents": {"mode": "deepseek"}},
                metadata_only=True)
            self.assertEqual(metadata[0]["path"], str(attachment.resolve()))
            self.assertNotIn("text", metadata[0])
            self.assertNotIn("file_id", metadata[0])
            daemon._parse_document.assert_not_called()

    def test_shutdown_does_not_release_dependencies_before_draining(self):
        daemon = _load_daemon()
        servers = Mock()
        runtime = Mock()
        daemon._AGENT_RUNTIME = runtime
        daemon._stop_daemon_workers = Mock(return_value=True)
        servers.close.return_value = False
        self.assertFalse(daemon._finish_daemon_shutdown(servers))
        runtime.peek.assert_not_called()
        runtime.close.assert_not_called()
        servers.close.return_value = True
        runtime.peek.return_value.close.return_value = False
        self.assertFalse(daemon._finish_daemon_shutdown(servers))
        runtime.close.assert_not_called()
        runtime.peek.return_value.close.return_value = True
        self.assertTrue(daemon._finish_daemon_shutdown(servers))
        runtime.close.assert_called_once()

    def test_validate_accepts_and_rejects(self):
        key = ("POST", "/v1/chat")
        self.assertEqual(validate_response(key, 200, {"reply": "hi", "session_id": "s"}), [])
        errors = validate_response(key, 500, {"reply": 1})
        self.assertTrue(any("status" in item for item in errors))
        self.assertTrue(any("session_id" in item for item in errors))

    def test_key_routes_have_contracts(self):
        agentd = _load_daemon()
        routes = set(agentd.build_api_router().routes())
        for key in _KEY_ROUTES:
            self.assertIn(key, routes, key)
            self.assertIn(key, SCHEMAS, key)

    def test_dispatched_response_matches_contract(self):
        agentd = _load_daemon()
        router = agentd.build_api_router()
        response = router.dispatch("GET", "/v1/aif/tasks", {}, lambda: {})
        self.assertIsNotNone(response)
        errors = validate_response(("GET", "/v1/aif/tasks"), response.status,
                                   response.body)
        self.assertEqual(errors, [])

    def test_qml_fields_are_covered_by_contracts(self):
        for key, fields in QML_FIELDS.items():
            self.assertIn(key, SCHEMAS, key)
            for field in fields:
                self.assertIn(field, SCHEMAS[key].required, (key, field))

    def test_http_backpressure_returns_503(self):
        agentd = _load_daemon()
        server = agentd.AgentHttpServer(("127.0.0.1", 0), object, router=object())
        try:
            for _ in range(server.max_concurrent_requests):
                server._request_slots.acquire()
            request = type("Request", (), {
                "sent": b"", "closed": False,
                "sendall": lambda self, data: setattr(self, "sent", self.sent + data),
                "close": lambda self: setattr(self, "closed", True)})()
            server.process_request(request, ("127.0.0.1", 1))
            self.assertIn(b"503", request.sent)
            self.assertTrue(request.closed)
        finally:
            server.server_close()

    def test_route_exception_returns_500_json(self):
        agentd = _load_daemon()
        from aif.terminal.http_router import HttpRouter

        previous = agentd._API_AUTH._enabled
        agentd._API_AUTH._enabled = False
        self.addCleanup(lambda: setattr(agentd._API_AUTH, "_enabled", previous))
        router = HttpRouter()

        def boom(_request):
            raise RuntimeError("boom")

        router.add("GET", "/boom", boom)
        server = agentd.AgentHttpServer(("127.0.0.1", 0), agentd.Handler,
                                        router=router)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = http.client.HTTPConnection(
                "127.0.0.1", server.server_address[1], timeout=5)
            connection.request("GET", "/boom")
            response = connection.getresponse()
            payload = json.loads(response.read())
            connection.close()
            self.assertEqual(response.status, 500)
            self.assertFalse(payload["ok"])
            self.assertTrue(payload["request_id"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_commands_require_token_when_enabled(self):
        agentd = _load_daemon()

        auth = agentd._API_AUTH
        previous_enabled, previous_token = auth._enabled, auth._token
        auth._enabled = True
        auth._token = "test-token"
        self.addCleanup(lambda: setattr(auth, "_enabled", previous_enabled))
        self.addCleanup(lambda: setattr(auth, "_token", previous_token))

        agentd._health_payload = lambda: {"ok": True, "diagnostics": "authorized"}
        router = agentd.build_api_router()
        for method in ("GET", "POST", "DELETE"):
            router.add(method, "/verb", lambda request: json_response({"method": request.method}))
        server = agentd.AgentHttpServer(("127.0.0.1", 0), agentd.Handler,
                                        router=router)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = http.client.HTTPConnection(
                "127.0.0.1", server.server_address[1], timeout=5)
            for method in ("GET", "POST", "DELETE"):
                with self.subTest(method=method):
                    connection.request(method, "/verb")
                    response = connection.getresponse()
                    response.read()
                    self.assertEqual(response.status, 401)
                    connection.request(method, "/verb", headers={"Authorization": "Bearer test-token"})
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.loads(response.read())["method"], method)
            connection.request("GET", "/health")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertNotIn("diagnostics", json.loads(response.read()))
            connection.request("GET", "/v1/health")
            response = connection.getresponse()
            response.read()
            self.assertEqual(response.status, 401)
            connection.request("GET", "/v1/health",
                               headers={"Authorization": "Bearer test-token"})
            response = connection.getresponse()
            payload = json.loads(response.read())
            connection.close()
            self.assertEqual(response.status, 200)
            self.assertEqual(payload["diagnostics"], "authorized")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_json_response_is_object(self):
        response = json_response({"ok": True})
        self.assertEqual(validate_response(("GET", "/v1/companion/state"),
                                            response.status, response.body), [])

    def test_surface_approval_round_trip_rechecks_the_android_target(self):
        agentd = _load_daemon()
        config = {"computer_control": {"enabled": True, "allow_android": True}}
        foreground = ["app.original"]
        called = []
        agentd.load_config = lambda: config
        agentd._tool_specs = lambda _cfg, _session: [
            {"type": "function", "function": {"name": "android_semantic"}}]
        agentd._mobile_device = lambda _cfg: "test-device"
        agentd._mobile_mcp_call = lambda _tool, _arguments: {
            "ok": True, "output": foreground[0]}
        agentd._android_package_for = lambda _goal: ""

        def fake_tool(name, args, _config, _session=""):
            called.append((name, args))
            return {"ok": True, "verified": True}

        agentd._execute_tool = fake_tool
        with tempfile.TemporaryDirectory() as temp:
            agentd.STATE_DIR = Path(temp)
            runtime = agentd._build_aif_runtime()
            try:
                agentd.aif_runtime = lambda: runtime
                router = agentd.build_api_router()
                request = {"goal": "test", "confirm": True, "operation_id": "surface-request"}
                wait = router.dispatch("POST", "/v1/android/semantic", {}, lambda: request)
                self.assertTrue(wait.body["requires_confirmation"])
                self.assertEqual(called, [])
                approval = {"approval_id": wait.body["approval"]["id"]}
                path = f"/v1/aif/tasks/{wait.body['task_id']}/resume"
                foreground[0] = "app.changed"
                stale = router.dispatch("POST", path, {}, lambda: approval)
                self.assertEqual(stale.body["task_status"], "waiting_confirmation")
                self.assertEqual(called, [])
                foreground[0] = "app.original"
                accepted = router.dispatch("POST", path, {}, lambda: approval)
                self.assertEqual(accepted.body["task_status"], "succeeded")
                again = router.dispatch("POST", "/v1/android/semantic", {}, lambda: request)
                self.assertEqual(again.body["task_id"], wait.body["task_id"])
                self.assertTrue(again.body["verified"])
                self.assertEqual(called, [("android_semantic", {"goal": "test", "confirm": True})])
            finally:
                runtime.registry.shutdown_workers()
                runtime.store.close()


if __name__ == "__main__":
    unittest.main()
