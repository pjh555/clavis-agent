"""HTTP routes for per-tool permission modes."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .http_router import HttpRouter, json_response


@dataclass(frozen=True)
class ToolPermissionDependencies:
    store: Callable[[], object]


def register_tool_permission_routes(
        router: HttpRouter, deps: ToolPermissionDependencies) -> None:
    def snapshot(request):
        limit = int(request.query_one("limit", "200") or 200)
        return json_response({"ok": True,
                              "permissions": deps.store().snapshot(limit)})

    def update(request):
        body = request.json()
        tool = str(body.get("tool") or "").strip()
        if not tool:
            return json_response({"ok": False, "error": "tool is required"},
                                 status=400)
        store = deps.store()
        action = str(body.get("action") or "set").lower()
        try:
            if action == "grant":
                store.grant(tool)
            elif action == "revoke":
                store.revoke(tool)
            elif action == "set":
                store.set_mode(tool, str(body.get("mode") or ""))
            else:
                return json_response(
                    {"ok": False, "error": "unknown action"}, status=400)
        except ValueError as error:
            return json_response({"ok": False, "error": str(error)}, status=400)
        return json_response({"ok": True, "tool": tool, "action": action})

    router.add("GET", "/v1/aif/tool-permissions", snapshot)
    router.add("POST", "/v1/aif/tool-permissions", update)
