"""L3 - Capability & Execution Runtime.

A capability is a typed, permission-labelled unit of work.  The registry is the
only path through which the cognitive runtime may touch the outside world, so
auditing, confirmation, idempotency and task recovery all live here.
"""
from __future__ import annotations

import hashlib
import inspect
import re
import json
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .approval import TaskApprovals
from .action_context import ActionContext, action_scope
from .events import EventStore
from .operations import OperationJournal
from .observability import TraceStore
from .resources import ResourceArbiter
from .desktop.targets import task_backends
from .exec_policy import ExecPolicy
from .trace import current_trace
from .workers import WorkerPool
from .protocol import (
    ActionPlan, ActionStep, AgentCapability, AgentDefinition,
    AgentExecutionMode, AgentLlmContext, AgentProfile, AgentType, RiskLevel,
    StepStatus, SubAgentDefinition, Task, TaskStatus, new_id,
)


# Tool name -> permission flag in computer_control (or an extension namespace).
TOOL_PERMISSIONS: dict[str, str] = {
    "list_installed_apps": "allow_launch",
    "open_app": "allow_launch",
    "open_url": "allow_launch",
    "desktop_ui_tree": "allow_windows",
    "desktop_ui_action": "allow_input",
    "list_windows": "allow_windows",
    "focus_window": "allow_windows",
    "list_monitors": "allow_windows",
    "annotate_document": "allow_windows",
    "focus_monitor": "allow_windows",
    "move_window_to_monitor": "allow_windows",
    "close_window": "allow_windows",
    "toggle_fullscreen": "allow_windows",
    "type_text": "allow_input",
    "press_key": "allow_input",
    "key_combo": "allow_input",
    "desktop_move": "allow_input",
    "desktop_click": "allow_input",
    "set_clipboard": "allow_clipboard",
    "get_clipboard": "allow_clipboard",
    "read_focused_app_text": "allow_input",
    "list_audio_devices": "allow_audio",
    "set_default_audio_device": "allow_audio",
    "set_audio_volume": "allow_audio",
    "create_document": "allow_documents",
    "office_get_status": "allow_documents",
    "office_get_context": "allow_documents",
    "office_insert_text": "allow_documents",
    "office_insert_table": "allow_documents",
    "office_format_selection": "allow_documents",
    "office_insert_image": "allow_documents",
    "office_edit_selected_image": "allow_documents",
    "read_attachment": "allow_documents",
    "web_search": "allow_web",
    "read_url": "allow_web",
    "manage_mcp": "allow_config",
    "manage_skill": "allow_config",
    "load_skill": "allow_skills",
    "run_shell": "allow_shell",
    "android_list_apps": "allow_android",
    "android_current_activity": "allow_android",
    "android_ui_dump": "allow_android",
    "android_tap": "allow_android",
    "android_find_and_tap": "allow_android",
    "android_swipe": "allow_android",
    "android_keyevent": "allow_android",
    "android_input_text": "allow_android",
    "android_screenshot": "allow_android",
    "android_semantic": "allow_android",
    "capture_screen": "allow_translate",
    "translate_text": "allow_translate",
    "translate_screen": "allow_translate",
    "analyze_image": "allow_translate",
    "list_transfer_devices": "allow_transfer",
    "send_file_to_device": "allow_transfer",
    "pull_file_from_device": "allow_transfer",
    "receive_files_from_phone": "allow_transfer",
}

TOOL_RISK: dict[str, RiskLevel] = {
    "run_shell": RiskLevel.HIGH,
    "close_window": RiskLevel.MEDIUM,
    "type_text": RiskLevel.MEDIUM,
    "press_key": RiskLevel.MEDIUM,
    "key_combo": RiskLevel.MEDIUM,
    "desktop_move": RiskLevel.LOW,
    "desktop_click": RiskLevel.HIGH,
    "desktop_ui_action": RiskLevel.HIGH,
    "open_app": RiskLevel.MEDIUM,
    "set_clipboard": RiskLevel.MEDIUM,
    "read_focused_app_text": RiskLevel.MEDIUM,
    "manage_mcp": RiskLevel.MEDIUM,
    "manage_skill": RiskLevel.MEDIUM,
    "focus_monitor": RiskLevel.LOW,
    "annotate_document": RiskLevel.LOW,
    "move_window_to_monitor": RiskLevel.MEDIUM,
    "android_tap": RiskLevel.MEDIUM,
    "android_input_text": RiskLevel.MEDIUM,
    "android_semantic": RiskLevel.MEDIUM,
    "app_task": RiskLevel.MEDIUM,
    "delegate_subagents": RiskLevel.MEDIUM,
    "android_keyevent": RiskLevel.MEDIUM,
    "open_url": RiskLevel.LOW,
    "translate_text": RiskLevel.LOW,
    "translate_screen": RiskLevel.LOW,
    "analyze_image": RiskLevel.LOW,
    "capture_screen": RiskLevel.LOW,
    "office_get_status": RiskLevel.LOW,
    "office_get_context": RiskLevel.MEDIUM,
    "office_insert_text": RiskLevel.MEDIUM,
    "office_insert_table": RiskLevel.MEDIUM,
    "office_format_selection": RiskLevel.MEDIUM,
    "office_insert_image": RiskLevel.MEDIUM,
    "office_edit_selected_image": RiskLevel.HIGH,
    "list_transfer_devices": RiskLevel.LOW,
    "send_file_to_device": RiskLevel.HIGH,
    "pull_file_from_device": RiskLevel.HIGH,
    "receive_files_from_phone": RiskLevel.HIGH,
}

SIDE_EFFECT_TOOLS = {
    "open_app", "desktop_ui_action",
    "open_url", "focus_window", "close_window", "toggle_fullscreen",
    "focus_monitor", "move_window_to_monitor",
    "type_text", "press_key", "key_combo", "desktop_move", "desktop_click",
    "read_focused_app_text",
    "set_clipboard", "set_default_audio_device",
    "set_audio_volume", "create_document", "office_get_status", "office_get_context",
    "office_insert_text", "office_insert_table", "office_format_selection",
    "office_insert_image", "office_edit_selected_image", "manage_mcp", "manage_skill",
    "run_shell", "android_tap", "android_find_and_tap",
    "android_swipe", "android_keyevent", "android_input_text",
    "android_semantic", "app_task", "delegate_subagents",
    "send_file_to_device", "pull_file_from_device", "receive_files_from_phone",
}

# These adapters can ask for confirmation during preflight, before mutation.
PREFLIGHT_CONFIRM_TOOLS = frozenset(("app_task", "android_semantic"))

DEFAULT_PERMISSIONS = {
    "allow_windows": True, "allow_launch": True, "allow_input": True,
    "allow_clipboard": True, "allow_audio": True, "allow_android": True,
    "allow_documents": True, "allow_web": True, "allow_config": True,
"allow_shell": False, "allow_skills": True,
    "allow_translate": True, "allow_transfer": True,
}


@dataclass
class PermissionDecision:
    allowed: bool
    reason: str = ""
    risk: RiskLevel = RiskLevel.LOW
    requires_confirmation: bool = False
    permission: str = ""
    permission_mode: str = ""

    def to_dict(self) -> dict:
        return {"allowed": self.allowed, "reason": self.reason,
                "risk": self.risk.value, "requires_confirmation": self.requires_confirmation,
                "permission": self.permission,
                "permission_mode": self.permission_mode}


class PermissionPolicy:
    """Config-driven permission gate with a conservative default."""

    def __init__(self, config_provider: Callable[[], dict] | None = None):
        self.config_provider = config_provider or (lambda: {})
        self.exec_policy = ExecPolicy(self.config_provider)
        self._config_error = ""

    def _config(self) -> dict:
        try:
            config = self.config_provider() or {}
            self._config_error = ""
            return config
        except Exception as error:
            self._config_error = str(error)
            return {}

    def check(self, capability_name: str, risk: RiskLevel = RiskLevel.LOW,
              permission: str = "", arguments: Mapping[str, Any] | None = None
              ) -> PermissionDecision:
        config = self._config()
        if self._config_error:
            return PermissionDecision(
                False, f"策略配置读取失败，已阻止执行：{self._config_error}",
                risk, False, permission)
        cc = config.get("computer_control") if isinstance(config.get("computer_control"), dict) else {}
        if cc.get("enabled") is False:
            return PermissionDecision(False, "电脑操作已在 Agent 设置中关闭", risk, False, "")
        permission = permission or TOOL_PERMISSIONS.get(capability_name, "")
        if capability_name.startswith("mcp__"):
            mcp = config.get("mcp") if isinstance(config.get("mcp"), dict) else {}
            allowed = mcp.get("enabled") is not False
            if not allowed:
                return PermissionDecision(False, "MCP 未启用",
                                          RiskLevel.MEDIUM, False, "mcp")
            execution = self.exec_policy.evaluate(capability_name, arguments)
            if not execution.allowed:
                return PermissionDecision(False, execution.reason,
                                          RiskLevel.MEDIUM, False, "mcp")
            return PermissionDecision(True, execution.reason,
                                      RiskLevel.MEDIUM,
                                      execution.requires_confirmation, "mcp")
        if capability_name == "app_task":
            backend = (arguments or {}).get("backend", "auto")
            if backend not in task_backends(cc):
                return PermissionDecision(False, "应用后端未获授权，请显式选择可用后端", risk, False, "")
        if capability_name == "desktop_ui_action" and cc.get("allow_windows") is False:
            return PermissionDecision(False, "权限 allow_windows 已关闭", risk, False, "allow_windows")
        if permission:
            allowed = cc.get(permission, DEFAULT_PERMISSIONS.get(permission, True)) is not False
            if not allowed:
                return PermissionDecision(False, f"权限 {permission} 已关闭", risk, False, permission)
        execution = self.exec_policy.evaluate(capability_name, arguments)
        if not execution.allowed:
            return PermissionDecision(False, execution.reason, risk, False, permission)
        requires_confirmation = (risk is RiskLevel.HIGH or
                                 execution.requires_confirmation)
        return PermissionDecision(True, execution.reason, risk,
                                  requires_confirmation, permission)


# Default upper bounds for tools known to do slow I/O (network, adb, OCR).
# 0 means unlimited; a longer task can still be capped by the caller.
TOOL_TIMEOUTS: dict[str, float] = {
    "app_task": 90.0,
    "delegate_subagents": 240.0,
    "android_semantic": 60.0,
    "translate_screen": 60.0,
    "capture_screen": 30.0,
    "ocr_image": 60.0,
    "web_search": 30.0,
    "read_url": 30.0,
    "run_shell": 60.0,
}


@dataclass
class Capability:
    name: str
    description: str = ""
    parameters: dict[str, Any] = field(default_factory=dict)
    handler: Callable[..., Any] | None = None
    permission: str = ""
    risk: RiskLevel = RiskLevel.LOW
    side_effect: bool = False
    idempotent: bool = False
    tags: list[str] = field(default_factory=list)
    enabled: Callable[[], bool] | None = None
    timeout_seconds: float = 0.0
    category: str = ""
    summary: str = ""
    search_hint: str = ""
    scope: list[str] = field(default_factory=list)
    rejects: str = ""
    preload: bool = False

    def spec(self) -> dict:
        function = {
            "name": self.name, "description": self.description,
            "parameters": self.parameters,
        }
        for key, value in (("category", self.category),
                           ("summary", self.summary),
                           ("searchHint", self.search_hint),
                           ("scope", list(self.scope)),
                           ("rejects", self.rejects),
                           ("preload", self.preload)):
            if value:
                function[key] = value
        return {"type": "function", "function": function}


@dataclass
class ExecutionResult:
    ok: bool
    output: Any = None
    error: str = ""
    capability: str = ""
    risk: str = "low"
    duration_ms: int = 0
    requires_confirmation: bool = False
    cached: bool = False
    timed_out: bool = False
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "output": self.output,
            "error": self.error,
            "capability": self.capability,
            "risk": self.risk,
            "duration_ms": self.duration_ms,
            "requires_confirmation": self.requires_confirmation,
            "cached": self.cached,
            "timed_out": self.timed_out,
            "meta": self.meta,
        }


class CapabilityRegistry:
    def __init__(self, policy: PermissionPolicy | None = None,
                 store: EventStore | None = None,
                 confirm: Callable[[str, dict, PermissionDecision], bool] | None = None,
                 operations: OperationJournal | None = None,
                 workers: WorkerPool | None = None,
                 traces: TraceStore | None = None,
                 resources: ResourceArbiter | None = None):
        self.policy = policy or PermissionPolicy()
        self.store = store
        self.confirm = confirm
        self.operations = operations
        self.workers = workers or WorkerPool(limit=8)
        self.traces = traces
        self.resources = resources
        self._capabilities: dict[str, Capability] = {}
        self._idempotency: dict[str, ExecutionResult] = {}
        self._lock = threading.RLock()

    def timeout_stats(self) -> dict:
        return self.workers.stats()

    def shutdown_workers(self, timeout: float = 2.0) -> dict:
        """Join timed-out handlers before the process closes its databases."""
        return self.workers.shutdown(timeout)

    def register(self, capability: Capability) -> None:
        with self._lock:
            self._capabilities[capability.name] = capability

    def unregister(self, name: str) -> None:
        with self._lock:
            self._capabilities.pop(name, None)

    def get(self, name: str) -> Capability | None:
        return self._capabilities.get(name)

    def names(self) -> list[str]:
        return sorted(self._capabilities)

    def specs(self) -> list[dict]:
        return [cap.spec() for cap in self._capabilities.values()
                if cap.enabled is None or cap.enabled()]

    def scoped_tools(self, specs: Iterable[Mapping[str, Any]],
                     executor: Callable[[str, dict, str], dict]) -> CapabilityRegistry:
        """Bind one request's tool catalog and adapters to shared execution services."""
        scope = CapabilityRegistry(self.policy, self.store, self.confirm,
                                   self.operations, self.workers, self.traces,
                                   self.resources)
        scope.sync_tool_specs(specs, executor)
        return scope

    def sync_tool_specs(self, specs: Iterable[Mapping[str, Any]],
                        executor: Callable[[str, dict, str], dict]) -> None:
        """Bridge legacy OpenAI tool specs into typed capabilities.

        The legacy executor keeps ownership of the implementation while the
        registry adds permission checks, audit records, risk labels and task
        semantics.  This is the incremental L1/L3 extraction path.
        """
        with self._lock:
            self._capabilities.clear()
            for spec in specs:
                function = spec.get("function") if isinstance(spec, Mapping) else None
                if not isinstance(function, Mapping):
                    continue
                name = str(function.get("name") or "")
                if not name:
                    continue
                tool_name = name
                side_effect = tool_name in SIDE_EFFECT_TOOLS or tool_name.startswith("mcp__")
                capability = Capability(
                    name=tool_name,
                    description=str(function.get("description") or ""),
                    parameters=dict(function.get("parameters") or {}),
                    permission=TOOL_PERMISSIONS.get(tool_name, ""),
                    risk=TOOL_RISK.get(tool_name, RiskLevel.LOW),
                    side_effect=side_effect,
                    # UI observations mint one-shot, revision-bound snapshot IDs.
                    idempotent=not side_effect and tool_name != "desktop_ui_tree",
                    tags=list(function.get("tags") or [])
                    or (["mcp"] if tool_name.startswith("mcp__") else []),
                    timeout_seconds=TOOL_TIMEOUTS.get(tool_name, 0.0),
                    category=str(function.get("category") or ""),
                    summary=str(function.get("summary") or ""),
                    search_hint=str(function.get("searchHint")
                                    or function.get("search_hint") or ""),
                    scope=list(function.get("scope") or []),
                    rejects=str(function.get("rejects") or ""),
                    preload=bool(function.get("preload") is True),
                    handler=self._make_handler(executor, tool_name),
                )
                self._capabilities[tool_name] = capability

    @staticmethod
    def _make_handler(executor: Callable[[str, dict, str], dict], name: str):
        def handler(arguments: dict, session_id: str = "") -> dict:
            return executor(name, arguments, session_id)
        return handler

    def execute(self, name: str, arguments: Mapping[str, Any] | None = None, *,
                session_id: str = "", confirmed: bool = False,
                task_id: str = "", operation_id: str = "",
                retry_uncertain: bool = False,
                authorize: Callable[[], bool] | None = None,
                cancelled: Callable[[], bool] | None = None,
                require_approval: bool = False,
                fresh_read: bool = False,
                flow: Any | None = None,
                taint: Any | None = None,
                policy_lock: Any | None = None) -> ExecutionResult:
        arguments = dict(arguments or {})
        capability = self._capabilities.get(name)
        if capability is None:
            return ExecutionResult(False, error=f"未知能力：{name}", capability=name)
        if capability.enabled is not None and not capability.enabled():
            return ExecutionResult(False, error="该能力当前不可用", capability=name)
        try:
            def evaluate():
                if hasattr(self.policy, "decide"):
                    from .policy import PolicyRequest
                    return self.policy.decide(PolicyRequest(
                        name, arguments, capability.risk, capability.permission,
                        flow=flow, taint=taint))
                if flow is not None or taint is not None:
                    from .policy import PolicyEngine, PolicyRequest
                    from .exec_policy import ExecPolicy
                    engine = PolicyEngine(
                        self.policy,
                        ExecPolicy(getattr(self.policy, "config_provider",
                                           lambda: {})))
                    return engine.decide(PolicyRequest(
                        name, arguments, capability.risk, capability.permission,
                        flow=flow, taint=taint))
                return self.policy.check(
                    name, capability.risk, capability.permission,
                    arguments=arguments)

            if policy_lock is None:
                decision = evaluate()
            else:
                with policy_lock:
                    decision = evaluate()
        except Exception as error:
            # Policy evaluation is a security boundary.  An exception must
            # deny the call, not fall through to permission checks.
            return ExecutionResult(
                False, error=f"策略评估失败，已阻止执行：{error}",
                capability=name, risk=capability.risk.value,
                meta={"policy_error": str(error)})
        if not decision.allowed:
            self._audit("capability", name, decision, arguments, allowed=False, task_id=task_id)
            return ExecutionResult(False, error=decision.reason, capability=name,
                                   risk=decision.risk.value,
                                   meta={"permission": decision.to_dict()})
        needs_approval = (require_approval or decision.requires_confirmation
                          or (name in PREFLIGHT_CONFIRM_TOOLS and arguments.get("confirm") is True))
        if needs_approval and not confirmed:
            if not require_approval and self.confirm and self.confirm(name, arguments, decision):
                confirmed = True
            else:
                self._audit("capability", name, decision, arguments, allowed=False, task_id=task_id)
                if self.traces is not None:
                    try:
                        self.traces.record(
                            current_trace(), "span_" + new_id("approval"),
                            kind="approval", name=name, status="waiting",
                            attrs={"task_id": task_id, "capability": name,
                                   "risk": decision.risk.value})
                    except Exception:
                        pass
                return ExecutionResult(False, error="该操作需要用户确认", capability=name,
                                       risk=decision.risk.value, requires_confirmation=True,
                                       meta={"permission": decision.to_dict()})
        journal_id = ""
        claim_token = ""
        retry_failed = False
        if self.operations is not None and capability.side_effect:
            operation_id = operation_id or new_id("operation")
            try:
                record = self.operations.begin(
                    operation_id=operation_id, capability=name,
                    arguments=arguments,
                    arguments_hash=self.operations.arguments_hash(arguments),
                    task_id=task_id, session_id=session_id,
                    trace_id=current_trace())
            except Exception as error:
                self._audit("capability", name, decision, arguments, allowed=False,
                            task_id=task_id,
                            detail={"error": f"operation journal unavailable: {error}"})
                return ExecutionResult(
                    False, error=f"操作日志不可用，已阻止执行：{error}",
                    capability=name, risk=decision.risk.value,
                    meta={"operation_id": operation_id,
                          "journal_error": str(error)})
            if record.status == "done":
                self._audit("capability", name, decision, arguments, allowed=True,
                            task_id=task_id,
                            detail={"operation_id": operation_id, "replayed": True})
                return ExecutionResult(
                    True, record.output, record.error, name, decision.risk.value,
                    0, False, True, False,
                    {"permission": decision.to_dict(),
                     "operation_id": operation_id, "replayed": True,
                     "trace_id": current_trace()})
            if record.status == "conflict":
                return ExecutionResult(
                    False, error=record.error or "operation id conflict",
                    capability=name, risk=decision.risk.value,
                    meta={"operation_id": operation_id, "conflict": True})
            retry_failed = record.status == "failed" and retry_uncertain is True
            if record.status in ("claimed", "running", "uncertain", "failed") \
                    and not retry_failed:
                reason = {
                    "claimed": "同一操作正在其他执行器中运行，已阻止重复执行",
                    "running": "上次操作已开始但结果未知，已阻止自动重试",
                    "uncertain": "上次操作超时且结果未知，已阻止自动重试",
                    "failed": "上次操作失败，需确认后再重试",
                }[record.status]
                self._audit("capability", name, decision, arguments, allowed=False,
                            task_id=task_id,
                            detail={"operation_id": operation_id,
                                    "previous_status": record.status,
                                    "blocked": "uncertain"})
                return ExecutionResult(
                    False, error=reason, capability=name,
                    risk=decision.risk.value, requires_confirmation=True,
                    meta={"operation_id": operation_id,
                          "previous_status": record.status,
                          "uncertain": True,
                          "previous_error": record.error})
            try:
                claim_token = self.operations.claim(
                    operation_id, retry_failed=retry_failed)
            except Exception as error:
                self._audit("capability", name, decision, arguments, allowed=False,
                            task_id=task_id,
                            detail={"error": f"operation claim failed: {error}"})
                return ExecutionResult(
                    False, error=f"操作日志不可用，已阻止执行：{error}",
                    capability=name, risk=decision.risk.value,
                    meta={"operation_id": operation_id,
                          "journal_error": str(error)})
            if not claim_token:
                self._audit("capability", name, decision, arguments, allowed=False,
                            task_id=task_id,
                            detail={"operation_id": operation_id,
                                    "blocked": "concurrent"})
                return ExecutionResult(
                    False, error="同一操作正在其他执行器中运行，已阻止重复执行",
                    capability=name, risk=decision.risk.value,
                    requires_confirmation=True,
                    meta={"operation_id": operation_id,
                          "previous_status": record.status,
                          "uncertain": True})
            journal_id = operation_id
        key = ""
        if capability.idempotent and not capability.side_effect and not fresh_read:
            key = hashlib.sha256(
                json.dumps((name, session_id, arguments), ensure_ascii=False,
                           sort_keys=True).encode()
            ).hexdigest()
            cached = self._idempotency.get(key)
            if cached is not None:
                return ExecutionResult(cached.ok, cached.output, cached.error, name,
                                       cached.risk, 0, False, True,
                                       cached.timed_out, dict(cached.meta))
        start = time.monotonic()
        trace_started = time.time()

        stopped = threading.Event()

        def should_stop() -> bool:
            return stopped.is_set() or (cancelled is not None and cancelled())

        def invoke_claimed() -> ExecutionResult:
            # A cancellation may arrive while the worker waits for the device.
            if should_stop():
                release_claim()
                return ExecutionResult(False, error="action stopped before dispatch",
                                       capability=name, meta={"not_started": True})
            if authorize is not None and not authorize():
                release_claim()
                return ExecutionResult(False, error="确认已过期或操作目标已变更",
                                       capability=name, risk=decision.risk.value,
                                       meta={"approval_stale": True})
            guarded_task = ""
            if task_id and self.store is not None:
                if self.store.task_status(task_id) != TaskStatus.RUNNING.value:
                    raise RuntimeError("task is no longer running")
                if journal_id and self.operations.path.resolve() == self.store.path.resolve():
                    guarded_task = task_id
            if journal_id and not self.operations.mark_running(
                    journal_id, claim_token, running_task=guarded_task):
                raise RuntimeError("operation claim expired or task stopped before execution")
            uncertain = False
            try:
                with action_scope(ActionContext(
                        journal_id or operation_id, task_id, session_id, should_stop)):
                    raw = handler(*args)
                if (name in PREFLIGHT_CONFIRM_TOOLS and not confirmed and isinstance(raw, dict)
                        and raw.get("requires_confirmation") is True):
                    if journal_id and not self.operations.defer_preflight(journal_id, claim_token):
                        raise RuntimeError("preflight outcome could not be recorded")
                    return ExecutionResult(
                        False, raw, str(raw.get("error") or "需要用户确认"),
                        name, decision.risk.value, requires_confirmation=True,
                        meta={"permission": decision.to_dict()})
                if isinstance(raw, dict):
                    ok = bool(raw.get("ok", "error" not in raw))
                    output = raw.get("output", raw)
                    error = str(raw.get("error") or "")
                    uncertain = raw.get("uncertain") is True
                else:
                    ok, output, error = True, raw, ""
            except BaseException as exc:
                ok, output, error, uncertain = False, None, str(exc), True
                if not isinstance(exc, Exception):
                    if journal_id:
                        self.operations.finish(operation_id=journal_id, token=claim_token,
                                               ok=False, error=error, uncertain=True)
                    raise
            result = ExecutionResult(ok, output, error, name, decision.risk.value,
                                     int((time.monotonic() - start) * 1000),
                                     meta={"permission": decision.to_dict()})
            if journal_id:
                try:
                    if not self.operations.finish(
                            operation_id=journal_id, token=claim_token, ok=ok,
                            output=output if ok else None, error=error, uncertain=uncertain):
                        raise RuntimeError("operation result rejected")
                except Exception as exc:
                    result.ok = False
                    result.error = "operation outcome could not be recorded"
                    result.meta["journal_error"] = str(exc)
                    uncertain = True
                result.meta["operation_id"] = journal_id
            if uncertain:
                result.ok = False
                result.meta["uncertain"] = True
            return result

        def release_claim() -> None:
            if journal_id:
                self.operations.release(journal_id, claim_token)

        def invoke() -> ExecutionResult:
            if should_stop():
                release_claim()
                return ExecutionResult(False, error="action stopped before dispatch",
                                       capability=name, meta={"not_started": True})
            if self.resources is None:
                return invoke_claimed()
            # Acquire inside the actual worker: a caller timeout is not proof
            # that the handler has stopped touching the device.
            with self.resources.acquire(name) as conflicts:
                if not conflicts:
                    return invoke_claimed()
                release_claim()
                return ExecutionResult(
                    False, error="设备资源正在使用，请稍后再试", capability=name,
                    risk=decision.risk.value, meta={"resource_busy": list(conflicts)})

        try:
            handler = capability.handler
            if handler is None:
                raise RuntimeError("capability has no handler")
            signature = inspect.signature(handler)
            handler_arguments = (dict(arguments, confirm=confirmed is True)
                                 if name in PREFLIGHT_CONFIRM_TOOLS else arguments)
            args = ((handler_arguments, session_id) if len(signature.parameters) >= 2
                    else (handler_arguments,))
            timeout = max(0.0, float(capability.timeout_seconds or 0))
            if timeout > 0:
                outcome = self.workers.run(invoke, timeout)
                if outcome.overloaded:
                    result = ExecutionResult(
                        False, error="并发超时任务过多，请稍后重试", capability=name,
                        risk=decision.risk.value, timed_out=True,
                        meta={"permission": decision.to_dict(), "overloaded": True})
                    release_claim()
                elif outcome.timed_out:
                    stopped.set()
                    result = ExecutionResult(
                        False, error=f"能力执行超时（{timeout:g}s）", capability=name,
                        risk=decision.risk.value, timed_out=True,
                        duration_ms=int((time.monotonic() - start) * 1000),
                        meta={"permission": decision.to_dict()})
                    if journal_id:
                        result.meta["uncertain"] = True
                        result.requires_confirmation = True
                elif outcome.error is not None:
                    raise outcome.error
                else:
                    result = outcome.value
            else:
                result = invoke()
        except Exception as error:
            result = ExecutionResult(False, error=str(error), capability=name,
                                     risk=decision.risk.value,
                                     duration_ms=int((time.monotonic() - start) * 1000))
            try:
                release_claim()
            except Exception as release_error:
                result.meta["journal_error"] = str(release_error)
        if journal_id:
            result.meta["operation_id"] = journal_id
        if key and result.ok:
            with self._lock:
                self._idempotency[key] = result
                if len(self._idempotency) > 512:
                    self._idempotency.pop(next(iter(self._idempotency)))
        self._audit("capability", name, decision, arguments, allowed=result.ok,
                    task_id=task_id, detail={"duration_ms": result.duration_ms,
                                             "error": result.error})
        return result

    def _audit(self, actor: str, target: str, decision: PermissionDecision,
               arguments: Mapping[str, Any], *, allowed: bool, task_id: str = "",
               detail: Mapping[str, Any] | None = None) -> None:
        if self.store is None:
            return
        payload = {"arguments": dict(arguments), "task_id": task_id,
                   "trace_id": current_trace(),
                   "permission": decision.to_dict()}
        payload.update(dict(detail or {}))
        self.store.audit(actor, "execute", target, risk=decision.risk.value,
                         allowed=allowed, detail=payload)


# ---------------------------------------------------------------------------
# Task runtime
# ---------------------------------------------------------------------------


def _resolve_step_arguments(arguments: Mapping[str, Any], results: dict[str, Any]) -> dict[str, Any]:
    """Resolve ``{step_id.path.0.key}`` templates from earlier step results."""
    resolved: dict[str, Any] = {}

    def lookup(step_id: str, path: str) -> Any:
        if step_id not in results:
            return ""
        value: Any = results[step_id]
        for part in [item for item in path.split(".") if item]:
            if isinstance(value, Mapping) and part in value:
                value = value[part]
            elif isinstance(value, (list, tuple)) and part.isdigit() and int(part) < len(value):
                value = value[int(part)]
            else:
                return ""
        return value

    for key, value in dict(arguments).items():
        if isinstance(value, str) and value.startswith("{") and value.endswith("}"):
            expression = value[1:-1]
            step_id, _, path = expression.partition(".")
            resolved[key] = lookup(step_id, path)
        else:
            resolved[key] = value
    return resolved


# ---------------------------------------------------------------------------
# Declarative Agent OS runtime
# ---------------------------------------------------------------------------

_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

_BUILTINS: tuple[AgentDefinition, ...] = (
    AgentDefinition(
        id="default", name="Clavis", type=AgentType.BUILTIN,
        description="General desktop agent with the full tool catalog.",
        system_prompt="You are Clavis, a precise desktop agent. Prefer verified "
                      "actions and concise answers.",
        max_iterations=12, max_agent_depth=3,
        capabilities={AgentCapability.ENABLE_SUB_AGENT,
                      AgentCapability.ENABLE_CALLABLE},
        tags=["default", "desktop", "general"],
        search_hint="general desktop tasks, windows, files, web, Android",
    ),
    AgentDefinition(
        id="researcher", name="Researcher", type=AgentType.BUILTIN,
        description="Read-only web and document research agent.",
        system_prompt="You are a research agent. Search, read, cite and summarize. "
                      "Do not mutate the device.",
        tools_allowlist=["web_search", "read_url", "read_attachment",
                         "read_artifact", "list_artifacts", "tool_search"],
        preload_tools=["web_search", "read_url", "read_attachment"],
        max_iterations=8, max_agent_depth=1,
        tags=["research", "read-only", "web"],
        capabilities={AgentCapability.ENABLE_CALL_AS_TOOL},
        search_hint="search the web, read pages, summarize documents",
    ),
    AgentDefinition(
        id="reviewer", name="Reviewer", type=AgentType.BUILTIN,
        description="No-tool reviewer for reasoning, review and critique.",
        system_prompt="You are a rigorous reviewer. Analyze claims, identify "
                      "uncertainty and return a concise verdict. You have no tools.",
        max_iterations=1, max_agent_depth=0,
        tools_allowlist=[], preload_tools=[],
        tags=["review", "reasoning", "no-tools"],
        capabilities={AgentCapability.ENABLE_CALL_AS_TOOL},
        search_hint="review an answer, critique reasoning, verify a claim",
    ),
    AgentDefinition(
        id="operator", name="Operator", type=AgentType.BUILTIN,
        description="Desktop and Android operation agent.",
        system_prompt="You operate the desktop and Android device carefully. "
                      "Observe before acting, verify after acting and respect approvals.",
        tools_allowlist=[
            "desktop_ui_tree", "desktop_ui_action", "open_app",
            "list_windows", "focus_window", "open_url", "type_text",
            "press_key", "key_combo", "get_clipboard", "set_clipboard",
            "list_installed_apps", "list_audio_devices", "set_audio_volume",
            "read_focused_app_text", "list_monitors", "capture_screen",
            "ocr_image", "android_current_activity", "android_list_apps",
            "android_ui_dump", "android_find_and_tap", "android_tap",
            "android_input_text", "android_keyevent", "android_semantic",
            "app_task", "tool_search",
        ],
        preload_tools=["desktop_ui_tree", "desktop_ui_action", "list_windows", "open_url", "type_text",
                       "android_current_activity", "app_task"],
        max_iterations=16, max_agent_depth=1,
        tags=["operator", "android", "desktop"],
        capabilities={AgentCapability.ENABLE_CALL_AS_TOOL},
        search_hint="operate apps, windows, keyboard, Android, screenshots",
    ),
    AgentDefinition(
        id="delegator", name="Delegator", type=AgentType.BUILTIN,
        description="Delegates bounded subtasks to isolated child agents.",
        system_prompt="You decompose work and delegate independent subtasks. "
                      "Synthesize child results into one answer.",
        tools_allowlist=["delegate_subagents", "tool_search"],
        preload_tools=["delegate_subagents"],
        max_iterations=6, max_agent_depth=2,
        capabilities={AgentCapability.ENABLE_SUB_AGENT,
                      AgentCapability.ENABLE_CALLABLE,
                      AgentCapability.ENABLE_CALL_AS_TOOL},
        tags=["delegation", "subagents", "orchestration"],
        search_hint="delegate work, parallel research, child agents",
    ),
)


class AgentRegistry:
    def __init__(self, store: EventStore, *, base_dir: str | Path = ""):
        self.store = store
        self.base_dir = Path(base_dir).expanduser() if base_dir else Path("")
        self._builtins = {agent.id: agent for agent in _BUILTINS}

    def builtin_ids(self) -> set[str]:
        return set(self._builtins)

    def get(self, agent_id: str) -> AgentDefinition | None:
        value = str(agent_id or "")
        return self.store.get_agent_definition(value) or self._builtins.get(value)

    def list(self, *, limit: int = 100, query: str = "") -> list[AgentDefinition]:
        merged = dict(self._builtins)
        for agent in self.store.list_agent_definitions(limit=limit, query=query):
            merged[agent.id] = agent
        values = list(merged.values())
        if query:
            needle = query.casefold()
            values = [agent for agent in values
                      if needle in agent.name.casefold()
                      or needle in agent.description.casefold()
                      or any(needle in tag.casefold() for tag in agent.tags)
                      or needle in agent.search_hint.casefold()]
        return values[:max(1, int(limit))]

    def create(self, payload: dict) -> AgentDefinition:
        agent = AgentDefinition.from_dict(payload)
        if not _ID_RE.match(agent.id):
            raise ValueError("agent id must be 1-64 chars: letters, digits, . _ -")
        if agent.id in self._builtins or self.store.get_agent_definition(agent.id) is not None:
            raise ValueError(f"agent already exists: {agent.id}")
        agent.type = AgentType.CUSTOM
        return self.store.save_agent_definition(agent)

    def update(self, agent_id: str, payload: dict) -> AgentDefinition:
        current = self.get(agent_id)
        if current is None:
            raise KeyError(agent_id)
        if agent_id in self._builtins:
            # Builtins can be disabled/overridden in memory only via a custom
            # copy, but never silently mutate the builtin table.
            merged = current.to_dict()
            merged.update(dict(payload or {}))
            merged["id"] = agent_id
            agent = AgentDefinition.from_dict(merged)
        else:
            merged = current.to_dict()
            merged.update(dict(payload or {}))
            merged["id"] = agent_id
            agent = AgentDefinition.from_dict(merged)
        return self.store.save_agent_definition(agent)

    def delete(self, agent_id: str) -> bool:
        if agent_id in self._builtins:
            raise ValueError("builtin agents cannot be deleted")
        return self.store.delete_agent_definition(agent_id)

    def set_enabled(self, agent_id: str, enabled: bool) -> AgentDefinition | None:
        if agent_id in self._builtins:
            agent = self.get(agent_id)
            if agent is None:
                return None
            # Persist a disabled override copy so the builtin can be hidden.
            agent.type = AgentType.CUSTOM
            agent.enabled = bool(enabled)
            return self.store.save_agent_definition(agent)
        return self._set_enabled(agent_id, enabled)

    def _set_enabled(self, agent_id: str, enabled: bool) -> AgentDefinition | None:
        agent = self.store.get_agent_definition(agent_id)
        if agent is None:
            return None
        agent.enabled = bool(enabled)
        return self.store.save_agent_definition(agent)

    def subagent_specs(self, agent: AgentDefinition) -> list[SubAgentDefinition]:
        raw = agent.meta.get("subagents") if isinstance(agent.meta, dict) else None
        if not isinstance(raw, list):
            return []
        return [SubAgentDefinition.from_dict(item) for item in raw
                if isinstance(item, dict)]


class AgentDisabled(RuntimeError):
    pass


class AgentNotFound(KeyError):
    pass


def _merged_options(agent: AgentDefinition, request: Any) -> dict[str, Any]:
    options = dict(getattr(request, "options", {}) or {})
    if agent.tools_allowlist:
        options["tool_allowlist"] = list(agent.tools_allowlist)
    if agent.tools_denylist:
        options["tool_denylist"] = list(agent.tools_denylist)
    if agent.preload_tools:
        options["preload_tools"] = list(agent.preload_tools)
    options["agent_id"] = agent.id
    options["agent_name"] = agent.name
    options["agent_system"] = agent.effective_system_prompt(
        base_dir=agent.meta.get("base_dir") or "")
    options["agent_context"] = agent.llm_context.to_dict()
    options["max_steps"] = max(1, int(agent.max_iterations))
    options["max_agent_depth"] = max(0, int(agent.max_agent_depth))
    if agent.llm.model_id:
        options["model"] = agent.llm.model_id
    if agent.llm.provider:
        options["prefer_provider"] = agent.llm.provider
    if agent.meta.get("subagents"):
        options["agent_subagents"] = list(agent.meta.get("subagents") or [])
    return options


class AgentExecutor:
    def __init__(self, runner: Callable[[Any], Any], registry: AgentRegistry):
        self.runner = runner
        self.registry = registry

    def run(self, agent_id: str, request: Any) -> Any:
        agent = self.registry.get(agent_id)
        if agent is None:
            raise AgentNotFound(agent_id)
        if not agent.enabled:
            raise AgentDisabled(f"agent disabled: {agent_id}")
        options = _merged_options(agent, request)
        updated = replace(request, options=options)
        return self.runner(updated)


class AgentOS:
    def __init__(self, store: EventStore, runner: Callable[[Any], Any], *,
                 base_dir: str | Path = ""):
        self.store = store
        self.registry = AgentRegistry(store, base_dir=base_dir)
        self.executor = AgentExecutor(runner, self.registry)

    def list(self, *, query: str = "", limit: int = 100) -> list[dict]:
        return [agent.to_dict() for agent in
                self.registry.list(query=query, limit=limit)]

    def get(self, agent_id: str) -> dict | None:
        agent = self.registry.get(agent_id)
        return agent.to_dict() if agent is not None else None

    def create(self, payload: dict) -> dict:
        return self.registry.create(payload).to_dict()

    def update(self, agent_id: str, payload: dict) -> dict:
        return self.registry.update(agent_id, payload).to_dict()

    def delete(self, agent_id: str) -> bool:
        return self.registry.delete(agent_id)

    def set_enabled(self, agent_id: str, enabled: bool) -> dict | None:
        agent = self.registry.set_enabled(agent_id, enabled)
        return agent.to_dict() if agent is not None else None

    def run(self, agent_id: str, request: Any) -> Any:
        return self.executor.run(agent_id, request)

    def definition(self, agent_id: str) -> AgentDefinition | None:
        return self.registry.get(agent_id)
