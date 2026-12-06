"""Domain routes for interaction / agents / memory (stage B migration)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .http_router import HttpRouter, json_response


@dataclass
class InteractionRouteDependencies:
    snapshot: Callable[[], dict]
    replay: Callable[[int], dict]
    metrics: Callable[[], dict]
    agents: Callable[[], dict]
    reload_agents: Callable[[], dict]
    handle_event: Callable[[dict], dict]
    resume: Callable[[], dict]
    memory_recall: Callable[[str, str, int], list[dict]]
    verified_state: Callable[[str], dict]


def register_interaction_routes(router: HttpRouter, deps: InteractionRouteDependencies) -> None:
    router.add("GET", "/v1/interaction/snapshot", lambda r: json_response(deps.snapshot()))
    router.add("GET", "/v1/loop/state", lambda r: json_response(deps.snapshot()))

    def replay(request):
        try:
            turn_id = int(request.query_one("turn_id", "0"))
        except ValueError:
            turn_id = 0
        return json_response(deps.replay(turn_id))

    router.add("GET", "/v1/interaction/replay", replay)

    def verified_state(request):
        return json_response(deps.verified_state(
            str(request.query_one("task_id") or "")))

    router.add("GET", "/v1/intent/verified-state", verified_state)
    router.add("GET", "/v1/agents", lambda r: json_response(deps.agents()))

    def respond(event):
        result = deps.handle_event(event)
        if result.get("retryable"):
            return json_response(result, status=503, **{"Retry-After": "1"})
        return json_response(result)

    def handle(request):
        return respond(request.json())

    router.add("POST", "/v1/interaction/event", handle)
    router.add("POST", "/v1/loop/event", handle)
    router.add("POST", "/v1/loop/tick", lambda r: respond(
        {"kind": "tick", "force": bool(r.json().get("force"))}))
    def resume(_request):
        try:
            replayed = deps.resume()
        except Exception as error:
            return json_response({"ok": False, "replayed": [], "failed": 1,
                                  "error": str(error)}, status=500)
        failed = sum(1 for item in replayed if item.get("error"))
        reconciliation = sum(1 for item in replayed if item.get("reconciliation_required"))
        deferred = sum(1 for item in replayed if item.get("deferred"))
        return json_response({"ok": failed == 0 and reconciliation == 0 and deferred == 0,
                              "replayed": replayed, "failed": failed,
                              "deferred": deferred,
                              "reconciliation_required": reconciliation})

    router.add("POST", "/v1/interaction/resume", resume)
    router.add("POST", "/v1/agents/reload", lambda r: json_response(
        {"ok": True, **deps.reload_agents()}))

    def recall(request):
        body = request.json()
        try:
            limit = int(body.get("limit") or 8)
        except (TypeError, ValueError):
            limit = 8
        return json_response({"ok": True, "items": deps.memory_recall(
            str(body.get("query") or ""), str(body.get("tier") or ""), limit)})

    router.add("POST", "/v1/memory/recall", recall)
