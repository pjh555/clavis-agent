"""Domain routes for MCP management (stage B migration)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .http_router import HttpRouter, json_response


@dataclass
class McpRouteDependencies:
    status: Callable[[], dict]
    tools: Callable[[], list[dict]]
    call: Callable[[str, dict], dict]
    set_server: Callable[[str, Any], tuple[bool, str]]


def register_mcp_routes(router: HttpRouter, deps: McpRouteDependencies) -> None:
    router.add("GET", "/v1/mcp", lambda r: json_response({
        "ok": True, "servers": deps.status()}))
    router.add("GET", "/v1/mcp/tools", lambda r: json_response({
        "ok": True, "tools": deps.tools()}))
    router.add("POST", "/v1/mcp/tools", lambda r: json_response({
        "ok": True, "tools": deps.tools()}))

    def call(request):
        body = request.json()
        name = str(body.get("name") or "").strip()
        if not name:
            return json_response({"ok": False, "error": "缺少 MCP 工具名"}, status=400)
        arguments = body.get("arguments") if isinstance(body.get("arguments"), dict) else {}
        result = deps.call(name, arguments)
        return json_response(result, status=200 if result.get("ok") else 400)

    def set_server(request):
        body = request.json()
        name = str(body.get("name") or "").strip()
        if not name or len(name) > 64:
            return json_response({"error": "无效的名称"}, status=400)
        ok, error = deps.set_server(name, body.get("cfg"))
        if not ok:
            return json_response({"error": error}, status=400)
        return json_response({"ok": True, "servers": deps.status()})

    router.add("POST", "/v1/mcp/call", call)
    router.add("POST", "/v1/mcp/set", set_server)
