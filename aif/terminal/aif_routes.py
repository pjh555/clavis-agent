"""AIP and AIF runtime routes, independent from the concrete daemon."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from .http_router import HttpRequest, HttpRouter, json_response


@dataclass(frozen=True)
class AifRouteDependencies:
    schema: Callable[[], Mapping]
    status: Callable[[], Mapping]
    devices: Callable[[], list[dict]]
    tasks: Callable[[str], list[dict]]
    capabilities: Callable[[], Mapping]
    metrics: Callable[[], Mapping]
    handle_event: Callable[[Mapping], Mapping]
    resume_task: Callable[[str, bool, str], Mapping]
    cancel_task: Callable[[str], bool]
    operations: Callable[[], Mapping] = lambda: {}
    approvals: Callable[[], list[dict]] = lambda: []
    approve: Callable[[str, str], Mapping] = lambda task_id, approval_id: {}
    reject: Callable[[str, str], bool] = lambda task_id, approval_id: False
    trace: Callable[[str], list[dict]] = lambda trace_id: []


def _event_payload(body: Mapping) -> Mapping:
    if str(body.get("type") or "") in ("event", "intent", "plan", "task", "feedback") \
            and isinstance(body.get("payload"), dict):
        return body["payload"]
    return body


def register_aif_routes(router: HttpRouter, deps: AifRouteDependencies) -> None:
    router.add("GET", "/v1/aip/schema",
               lambda _request: json_response(dict(deps.schema())))
    router.add("GET", "/v1/aif/status",
               lambda _request: json_response({"ok": True, **dict(deps.status())}))
    router.add("GET", "/v1/aif/devices",
               lambda _request: json_response({"ok": True, "devices": deps.devices()}))
    router.add("GET", "/v1/aif/tasks", lambda request: json_response({
        "ok": True, "tasks": deps.tasks(request.query_one("session_id"))
    }))
    router.add("GET", "/v1/aif/capabilities",
               lambda _request: json_response(dict(deps.capabilities())))
    router.add("GET", "/v1/aif/metrics",
               lambda _request: json_response(dict(deps.metrics())))
    router.add("GET", "/v1/aif/operations",
               lambda _request: json_response({"ok": True,
                                               **dict(deps.operations())}))
    router.add("GET", "/v1/aif/traces/{trace_id}",
               lambda request: json_response({
                   "ok": True,
                   "trace_id": request.params["trace_id"],
                   "spans": deps.trace(request.params["trace_id"])}))
    router.add("GET", "/v1/aif/approvals",
               lambda _request: json_response({"ok": True,
                                               "approvals": deps.approvals()}))

    def approval_action(request: HttpRequest):
        approval_id = request.params["approval_id"]
        task_id = str(request.json().get("task_id") or "")
        action = request.params["action"]
        if not task_id:
            return json_response({"ok": False, "error": "missing task_id"},
                                 status=400)
        try:
            if action == "approve":
                return json_response(dict(deps.approve(task_id, approval_id)))
            if action == "reject":
                return json_response({"ok": deps.reject(task_id, approval_id)})
        except Exception as error:
            return json_response({"ok": False, "error": str(error)}, status=400)
        return json_response({"error": "not found"}, status=404)

    router.add("POST", "/v1/aif/approvals/{approval_id}/{action}",
               approval_action)

    def event(request: HttpRequest):
        try:
            return json_response(dict(deps.handle_event(_event_payload(request.json()))))
        except Exception as error:
            return json_response({"error": str(error)}, status=400)

    def task_action(request: HttpRequest):
        task_id = request.params["task_id"]
        action = request.params["action"]
        if action == "resume":
            retry = str(request.query_one("retry_uncertain") or "").lower()
            approval_id = request.json().get("approval_id")
            return json_response(dict(deps.resume_task(
                task_id, retry in ("1", "true", "yes"),
                approval_id if isinstance(approval_id, str) else "")))
        if action == "cancel":
            return json_response({"ok": deps.cancel_task(task_id)})
        return json_response({"error": "not found"}, status=404)

    router.add("POST", "/v1/aip/event", event)
    router.add("POST", "/v1/aif/tasks/{task_id}/{action}", task_action)
