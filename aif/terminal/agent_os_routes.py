"""HTTP routes for declarative Agent OS definitions and chat."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..capability import AgentDisabled
from ..cognitive.engine import TurnRequest
from ..protocol import Modality
from .http_router import HttpRouter, json_response


@dataclass(frozen=True)
class AgentOsRouteDependencies:
    service: Callable[[], Any]
    runtime: Callable[[], Any]


def register_agent_os_routes(router: HttpRouter,
                             deps: AgentOsRouteDependencies) -> None:
    def agents(request):
        return json_response({
            "ok": True,
            "agents": deps.service().list(
                query=request.query_one("q"),
                limit=int(request.query_one("limit", "100") or 100)),
        })

    def create(request):
        try:
            return json_response({"ok": True,
                                  "agent": deps.service().create(request.json())})
        except ValueError as error:
            return json_response({"ok": False, "error": str(error)}, status=400)

    def get(request):
        agent = deps.service().get(str(request.params.get("agent_id") or ""))
        if agent is None:
            return json_response({"ok": False, "error": "agent not found"},
                                 status=404)
        return json_response({"ok": True, "agent": agent})

    def update(request):
        try:
            return json_response({"ok": True, "agent": deps.service().update(
                str(request.params.get("agent_id") or ""), request.json())})
        except KeyError:
            return json_response({"ok": False, "error": "agent not found"},
                                 status=404)
        except ValueError as error:
            return json_response({"ok": False, "error": str(error)}, status=400)

    def delete(request):
        try:
            deleted = deps.service().delete(
                str(request.params.get("agent_id") or ""))
        except ValueError as error:
            return json_response({"ok": False, "error": str(error)}, status=400)
        return json_response({"ok": True, "deleted": deleted},
                             status=200 if deleted else 404)

    def enable(request):
        body = request.json()
        agent = deps.service().set_enabled(
            str(request.params.get("agent_id") or ""),
            body.get("enabled") is not False)
        if agent is None:
            return json_response({"ok": False, "error": "agent not found"},
                                 status=404)
        return json_response({"ok": True, "agent": agent})

    def chat(request):
        agent_id = str(request.params.get("agent_id") or "")
        body = request.json()
        message = str(body.get("message") or "").strip()
        if not message:
            return json_response({"ok": False, "error": "消息不能为空"},
                                 status=400)
        options = dict(body.get("options") or {})
        if body.get("discussion_only") is True:
            options["discussion_only"] = True
        request_value = TurnRequest(
            message=message,
            session_id=str(body.get("session_id") or ""),
            attachments=list(body.get("attachments") or []),
            terminal=deps.runtime().device.identity.terminal,
            modality=(Modality.VOICE if body.get("modality") == "voice"
                      else Modality.KEYBOARD),
            options=options)
        try:
            result = deps.service().run(agent_id, request_value)
        except KeyError:
            return json_response({"ok": False, "error": "agent not found"},
                                 status=404)
        except AgentDisabled as error:
            return json_response({"ok": False, "error": str(error)}, status=409)
        except Exception as error:
            return json_response({"ok": False, "error": str(error)}, status=500)
        task = result.task
        return json_response({
            "ok": result.task_status == "succeeded",
            "reply": result.reply,
            "session_id": result.session_id,
            "task_id": task.task_id if task is not None else "",
            "task_status": result.task_status,
            "usage": dict(result.usage or {}),
            "trace": list(result.trace or ()),
            "agent_id": agent_id,
        })

    router.add("GET", "/v1/agent-os/agents", agents)
    router.add("POST", "/v1/agent-os/agents", create)
    router.add("GET", "/v1/agent-os/agents/{agent_id}", get)
    router.add("PATCH", "/v1/agent-os/agents/{agent_id}", update)
    router.add("DELETE", "/v1/agent-os/agents/{agent_id}", delete)
    router.add("POST", "/v1/agent-os/agents/{agent_id}/enable", enable)
    router.add("POST", "/v1/agent-os/agents/{agent_id}/chat", chat)
