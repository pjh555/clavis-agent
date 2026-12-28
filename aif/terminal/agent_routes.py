"""Chat, intent, companion and activity route handlers."""
from __future__ import annotations

import json
import queue
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..protocol import Modality
from .http_router import StreamResponse


@dataclass(frozen=True)
class AgentRouteDependencies:
    chat: Callable[..., Any]
    config: Callable[[], dict]
    execution_run: Callable[[str, str, dict], Any]
    application: Callable[[], Any]
    subagents: Callable[[], Any]
    intent_suggester: Callable[[], Any]
    suggest_actions: Callable[[dict], dict]
    resolve_app: Callable[..., Any]
    installed_apps: Callable[[], list[dict]]
    focused_window: Callable[[dict], dict]
    activity: Callable[[], Any]


def _options(body: dict, *, stream: bool = False) -> dict:
    options = {"force_model": bool(body.get("force_model")),
               "confirmed": bool(body.get("confirmed"))}
    if stream:
        options["stream"] = True
    if body.get("discussion_only") is True:
        options["discussion_only"] = True
    if "answer_contract" in body:
        options["answer_contract"] = body["answer_contract"]
    return options


def _modality(body: dict):
    return Modality.VOICE if body.get("modality") == "voice" else Modality.KEYBOARD


def chat(deps: AgentRouteDependencies, body: dict) -> tuple[int, dict]:
    message = str(body.get("message") or "").strip()
    if not message:
        return 400, {"ok": False, "error": "消息不能为空"}
    session_id = str(body.get("session_id") or "").strip() or uuid.uuid4().hex
    try:
        return 200, deps.chat(
            deps.config(), message, session_id, body.get("attachments"),
            options=_options(body), terminal=body.get("terminal"),
            modality=_modality(body))
    except Exception as error:
        return 502, {"error": str(error), "session_id": session_id}


def chat_stream(deps: AgentRouteDependencies, body: dict):
    message = str(body.get("message") or "").strip()
    if not message:
        return 400, {"ok": False, "error": "消息不能为空"}
    session_id = str(body.get("session_id") or "").strip() or uuid.uuid4().hex
    events: "queue.Queue[dict | None]" = queue.Queue()
    outcome: dict[str, object] = {}

    def callback(event: dict) -> None:
        events.put(dict(event))

    def run() -> None:
        try:
            outcome["result"] = deps.chat(
                deps.config(), message, session_id, body.get("attachments"),
                options={**_options(body, stream=True),
                         "stream_callback": callback},
                terminal=body.get("terminal"), modality=_modality(body))
        except Exception as error:
            outcome["error"] = str(error)
        finally:
            events.put(None)

    def write(out) -> None:
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        while True:
            event = events.get()
            if event is None:
                break
            kind = str(event.get("type") or "delta")
            out(("event: " + kind + "\ndata: " +
                 json.dumps(event, ensure_ascii=False) + "\n\n").encode("utf-8"))
        if "error" in outcome:
            payload = {"type": "error", "error": outcome["error"]}
        else:
            payload = {"type": "done", "result": outcome.get("result") or {}}
        out(("event: " + str(payload["type"]) + "\ndata: " +
             json.dumps(payload, ensure_ascii=False) + "\n\n").encode("utf-8"))

    return 200, StreamResponse({
        "Content-Type": "text/event-stream; charset=utf-8",
        "Cache-Control": "no-cache", "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    }, write)


def subagents(deps: AgentRouteDependencies, body: dict) -> tuple[int, dict]:
    goal = str(body.get("goal") or "").strip()
    if not goal:
        return 400, {"ok": False, "error": "goal 不能为空"}
    from ..cognitive.subagents import SubagentSpec
    specs = [SubagentSpec.from_dict(item)
             for item in body.get("subagents") or ()
             if isinstance(item, dict)]
    if not specs:
        return 400, {"ok": False, "error": "至少需要一个 subagent"}
    results = deps.subagents().run_many(
        specs, goal, parent_session=str(body.get("session_id") or ""))
    return 200, {"ok": all(item.ok for item in results),
                 "results": [item.as_dict() for item in results]}


def intent_act(deps: AgentRouteDependencies, body: dict) -> tuple[int, dict]:
    message = str(body.get("message") or "").strip()
    if not message:
        return 400, {"ok": False, "acted": False, "error": "消息不能为空"}
    try:
        result = deps.execution_run("command", "intent", {
            "message": message,
            "request_id": str(body.get("request_id") or uuid.uuid4().hex),
            "window": (body.get("window")
                       if isinstance(body.get("window"), dict) else None)})
    except Exception as error:
        return 500, {"ok": False, "acted": False, "error": str(error)}
    if result is None:
        return 200, {"ok": True, "acted": False}
    return (200 if result.get("ok", True) else 400), result


def intent_suggest(deps: AgentRouteDependencies, body: dict) -> tuple[int, dict]:
    monitor = deps.config().get("monitor") or {}
    if isinstance(monitor, dict) and monitor.get("enabled") is False:
        return 200, {"ok": True, "proposals": [], "disabled": True}
    return 200, deps.intent_suggester().suggest(
        str(body.get("text") or ""), source=str(body.get("source") or "selection"),
        app=str(body.get("app") or ""), title=str(body.get("title") or ""),
        sensitivity=body.get("sensitivity"), length=int(body.get("length") or 0),
        multiline=body.get("multiline") is True)


def actions_suggest(deps: AgentRouteDependencies, body: dict) -> tuple[int, dict]:
    context = dict(body.get("context") if isinstance(body.get("context"), dict)
                   else body)
    config = deps.config()
    cfg = config.get("actions") or {}
    if isinstance(cfg, dict) and cfg.get("enabled") is False:
        return 400, {"ok": False, "error": "AI 动作建议已关闭"}
    perception = None
    if context.get("type") in ("app", "window"):
        app_id = str(context.get("app") or "")
        window = ({"app_id": app_id, "title": str(context.get("label") or "")}
                  if app_id else deps.focused_window(config))
        identity = deps.resolve_app(window, deps.installed_apps())
        perception = deps.application().perception_for_window(window, identity=identity)
        context["app_functions"] = perception.functions
        context["app_key"] = identity.key
    result = deps.suggest_actions(context)
    if perception is not None:
        result["app_perception"] = perception.as_dict()
    return 200, result


def companion_state(deps: AgentRouteDependencies, body: dict) -> tuple[int, dict]:
    return 200, deps.application().snapshot()


def companion_journal(deps: AgentRouteDependencies, body: dict) -> tuple[int, dict]:
    return 200, deps.application().companion_digest(
        hours=int(body.get("hours") or 24))


def companion_app_open(deps: AgentRouteDependencies, body: dict) -> tuple[int, dict]:
    try:
        pid = int(body.get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    window = {"id": body.get("id") or 0, "app_id": str(body.get("app_id") or ""),
              "app_name": str(body.get("app_name") or ""), "pid": pid,
              "title": str(body.get("title") or "")}
    if not window["app_id"] and not window["title"]:
        window = deps.focused_window(deps.config())
    result = deps.execution_run("event", "interaction", {
        "kind": "app_open", "window": window,
        "text": str(body.get("title") or "")})
    return (503 if result.get("retryable") else 200), result


def companion_tick(deps: AgentRouteDependencies, body: dict) -> tuple[int, dict]:
    result = deps.execution_run("event", "interaction", {"kind": "tick"})
    return (503 if result.get("retryable") else 200), result


def companion_selection(deps: AgentRouteDependencies, body: dict) -> tuple[int, dict]:
    window_id = body.get("window_id")
    if set(body) != {"window_id"} or type(window_id) is not int or window_id <= 0:
        return 400, {"ok": False, "status": "invalid_request"}
    return 200, deps.application().companion_selection(window_id)


def companion_execute(deps: AgentRouteDependencies, body: dict) -> tuple[int, dict]:
    turn_id, command_id = body.get("turn_id"), body.get("command_id")
    if (set(body) - {"turn_id", "command_id", "language"}
            or type(turn_id) is not int or turn_id <= 0
            or not isinstance(command_id, str)
            or not 0 < len(command_id) <= 64):
        return 400, {"ok": False, "status": "invalid_request"}
    result = deps.execution_run("command", "companion", body)
    return (200 if result.get("ok") else 409), result


def companion_feedback(deps: AgentRouteDependencies, body: dict) -> tuple[int, dict]:
    try:
        message_id = int(body.get("message_id") or 0)
    except (TypeError, ValueError):
        message_id = 0
    return 200, deps.application().companion_feedback(
        message_id, str(body.get("action") or ""))


def companion_sleep(deps: AgentRouteDependencies, body: dict) -> tuple[int, dict]:
    return 200, deps.application().companion_digest(
        hours=int(body.get("hours") or 24))


def activity_summary(deps: AgentRouteDependencies, body: dict) -> tuple[int, dict]:
    return 200, deps.activity().summary(int(body.get("hours") or 24))


def activity_timeline(deps: AgentRouteDependencies, body: dict) -> tuple[int, dict]:
    return 200, deps.activity().timeline(int(body.get("hours") or 24))


def activity_recommend(deps: AgentRouteDependencies, body: dict) -> tuple[int, dict]:
    return 200, deps.application().recommend()


def activity_clear(deps: AgentRouteDependencies, body: dict) -> tuple[int, dict]:
    return 200, {"ok": True, "removed": deps.activity().clear()}


def route_table(deps: AgentRouteDependencies) -> dict[str, Callable[[dict], tuple[int, dict]]]:
    return {
        "POST /v1/chat": lambda body: chat(deps, body),
        "POST /v1/chat/stream": lambda body: chat_stream(deps, body),
        "POST /v1/agent/subagents": lambda body: subagents(deps, body),
        "POST /v1/intent/act": lambda body: intent_act(deps, body),
        "POST /v1/intent/suggest": lambda body: intent_suggest(deps, body),
        "POST /v1/actions/suggest": lambda body: actions_suggest(deps, body),
        "GET /v1/companion/state": lambda body: companion_state(deps, body),
        "GET /v1/companion/journal": lambda body: companion_journal(deps, body),
        "POST /v1/companion/app-open": lambda body: companion_app_open(deps, body),
        "POST /v1/companion/selection": lambda body: companion_selection(deps, body),
        "POST /v1/companion/execute": lambda body: companion_execute(deps, body),
        "POST /v1/companion/tick": lambda body: companion_tick(deps, body),
        "POST /v1/companion/feedback": lambda body: companion_feedback(deps, body),
        "POST /v1/companion/sleep": lambda body: companion_sleep(deps, body),
        "GET /v1/activity/summary": lambda body: activity_summary(deps, body),
        "GET /v1/activity/timeline": lambda body: activity_timeline(deps, body),
        "GET /v1/activity/recommend": lambda body: activity_recommend(deps, body),
        "POST /v1/activity/clear": lambda body: activity_clear(deps, body),
    }
