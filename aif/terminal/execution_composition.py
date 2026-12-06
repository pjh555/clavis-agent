"""Bind terminal operations without importing the daemon or its transports."""
from __future__ import annotations

from typing import Any, Callable, Mapping

from ..cognitive.engine import TurnRequest, TurnResult
from ..cognitive.contract_review import is_decision_command, request_goal
from ..execution import ExecutionCore
from ..protocol import AIP_VERSION, Modality
from ..resources import ResourceArbiter


def turn_payload(result: TurnResult) -> dict:
    value = {
        "version": AIP_VERSION,
        "reply": result.reply,
        "session_id": result.session_id,
        "usage": result.usage,
        "trace": result.trace,
        "artifacts": result.artifacts,
        "files": result.files,
        "task_status": result.task_status,
    }
    aip_value = {}
    for field in ("observation", "intent", "plan", "task", "feedback"):
        payload = getattr(result, field)
        if payload is not None:
            aip_value[field] = payload.to_dict()
    if aip_value:
        value["aip"] = aip_value
    return value


def run_device_surface(resources: ResourceArbiter, capability: str,
                       action: Callable[[], dict]) -> tuple[int, dict]:
    """Share device exclusion with capability paths while preserving HTTP adapters."""
    with resources.acquire(capability) as conflicts:
        if conflicts:
            return 409, {"ok": False, "error": "设备资源正在使用，请稍后再试",
                         "resource_busy": list(conflicts)}
        return 200, action()


def build_execution_core(*, runtime: Callable[[], Any],
                         application: Callable[[], Any],
                         interaction: Callable[[], Any],
                         record_chat: Callable[[str], Any]) -> ExecutionCore:
    def chat(payload: Mapping[str, Any]) -> dict:
        message = str(payload.get("message") or "")
        if request_goal(message) is None and not is_decision_command(message):
            try:
                record_chat(message)
            except Exception:
                pass
        aif = runtime()
        request = TurnRequest(
            message=message, session_id=str(payload.get("session_id") or ""),
            attachments=list(payload.get("attachments") or []),
            terminal=payload.get("terminal") or aif.device.identity.terminal,
            modality=payload.get("modality") or Modality.KEYBOARD,
            options=dict(payload.get("options") or {}))
        return turn_payload(aif.handle_turn(request))

    core = ExecutionCore()
    core.register("command", "chat", chat)
    core.register("command", "intent", lambda value: application().intent_act(
        str(value.get("message") or ""),
        value.get("window") if isinstance(value.get("window"), dict) else None,
        operation_scope=str(value.get("request_id") or "")))
    core.register("command", "companion", lambda value: application().run_companion(
        value["turn_id"], value["command_id"], str(value.get("language") or "")))
    core.register("command", "capability", lambda value: runtime().submit_surface_action(
        str(value.get("name") or ""), dict(value.get("arguments") or {}),
        operation_id=str(value.get("operation_id") or "")))
    core.register("event", "interaction", lambda value: interaction().handle(dict(value)))
    core.register("event", "aip", lambda value: runtime().handle_event(value))
    core.register("task", "resume", lambda value: runtime().resume_task(
        str(value.get("task_id") or ""),
        confirmed=value.get("confirmed", True) is True,
        retry_uncertain=value.get("retry_uncertain", False) is True,
        approval_id=str(value.get("approval_id") or "")))
    core.register("task", "cancel", lambda value: runtime().cancel_task(
        str(value.get("task_id") or "")))
    core.register("task", "interaction_resume",
                  lambda _value: interaction().resume_pending())
    return core
