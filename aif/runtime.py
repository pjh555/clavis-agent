"""Composition root for the Aether Interaction Framework.

Wires L1-L7 together and exposes a small, stable surface to terminal adapters
(the Qt/QML shell today, a CLI or an XR runtime tomorrow).
"""
from __future__ import annotations

import os
import threading
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping

from . import protocol
from .approval import TargetProvider
from .artifacts import ArtifactStore
from .cost import CostTracker
from .otel import Telemetry
from .capability import (
    AgentOS, CapabilityRegistry, PermissionPolicy, TOOL_RISK,
)
from .cognitive.base import ModelRequest, ProviderError
from .cognitive.engine import CognitiveEngine, TurnRequest, TurnResult
from .cognitive.core import CognitiveCore
from .capability_semantics import CapabilityRegistrySemantics
from .capability_learning import CapabilityLearner
from .cognitive.utility import UtilityPolicy
from .cognitive.utility_learning import UtilityLearner
from .cognitive.deep_utility import DeepUtilityBandit
from .cognitive.offline_rl import DQNPolicy
from .cognitive.subagents import SubagentManager, SubagentSpec
from .memory_facade import UnifiedMemory
from .cognitive.factory import build_provider
from .cognitive.planner import Planner
from .cognitive.router import ModelRouter
from .device import DeviceFabric, detect_terminal
from .events import EventStore
from .feedback import FeedbackRouter
from .intent import IntentRuntime, InteractionState, build_context
from .memory import ContextGraph
from .memory_vectors import SemanticEmbedding
from .observability import TraceStore
from .operations import OperationJournal
from .policy import PolicyEngine
from .tool_permissions import ToolPermissionStore
from .exec_policy import ExecPolicy
from .execution_state import ExecutionState
from .unit_of_work import AgentUnitOfWork
from .resources import ResourceArbiter
from .planning import (
    Budget, LearningLoop, NodeKind, PlanMemory,
    PlanNode, PlanPlanner, PlanRun, PlanSearch, PlanService, PlanStatus,
    PlanStore, TaskPlan, ValueModel,
)
from .adapters.base import CompositeVerifier, GenericVerifier
from .world_model import WorldModel
from .workers import WorkerPool
from .perception import Observation, PerceptionRuntime, TextPerception
from .trace import current_trace, trace_scope
from .platform.android import AndroidPlatform
from .platform.base import CompositePlatform
from .platform.linux import LinuxWaylandPlatform
from .protocol import (
    ActionPlan, ActionStep, FeedbackChannel, InputEvent, Intent, IntentKind,
    Modality, Task, TaskStatus, TerminalKind,
    new_id, to_jsonable,
)


class AIFRuntime:
    def __init__(self, *,
                 config_provider: Callable[[], dict],
                 state_dir: str | Path,
                 history_load: Callable[[str], list[dict]],
                 history_save: Callable[[str, list[dict]], None],
                 specs_provider: Callable[[dict, str], list[dict]],
                 tool_executor: Callable[[str, dict, dict, str], dict],
                 environment_provider: Callable[[], dict],
                 prepare_attachments: Callable[[Any], list[dict]],
                 user_content_builder: Callable[[str, list[dict], str], Any],
                 attachment_history_text: Callable[[str, list[dict]], str],
                 collect_artifacts: Callable[[Any, set], list[dict]],
                 reply_files: Callable[[str, list[dict]], list[dict]],
                 register_attachments: Callable[[str, list[dict]], None] | None = None,
                 review_attachment_metadata: Callable[[Any], list[dict]] | None = None,
                 tts: Callable[[str, dict], dict] | None = None,
                 max_steps: int = 12,
                 approval_target: TargetProvider | None = None,
                 plan_verifier: Any | None = None):
        self.config_provider = config_provider
        config = config_provider()
        aif_cfg = config.get("aif") if isinstance(config.get("aif"), dict) else {}
        self.state_dir = Path(state_dir).expanduser()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.store = EventStore(self.state_dir / "aif.sqlite3")
        terminal = detect_terminal()
        explicit = str(aif_cfg.get("terminal") or "").lower()
        if explicit:
            try:
                terminal = TerminalKind(explicit)
            except ValueError:
                pass
        self.device = DeviceFabric(self.store, self.state_dir,
                                   name=str(aif_cfg.get("device_name") or ""),
                                   terminal=terminal)
        self.workers = WorkerPool(limit=8)
        self.traces = TraceStore(self.state_dir / "aif.sqlite3")
        self.resources = ResourceArbiter(self.state_dir / "resource-locks")
        from .terminal.extensions import ExtensionPolicy
        self.tool_permissions = ToolPermissionStore(self.store.path)
        policy = PolicyEngine(
            PermissionPolicy(config_provider), ExecPolicy(config_provider),
            mcp_allowed=lambda name: ExtensionPolicy(
                config_provider).allows(name),
            tool_permissions=self.tool_permissions)
        self.registry = CapabilityRegistry(
            policy, self.store,
            operations=OperationJournal(self.state_dir / "aif.sqlite3"),
            workers=self.workers, traces=self.traces,
            resources=self.resources)
        memory_cfg = config.get("memory") if isinstance(config.get("memory"), dict) else {}
        self.embedder = SemanticEmbedding(
            base_url=str(memory_cfg.get("embedding_base_url") or ""),
            model=str(memory_cfg.get("embedding_model") or ""))
        self.memory = ContextGraph(self.store, embedder=self.embedder)
        self.unified_memory = UnifiedMemory(self.store.path)
        self.feedback = FeedbackRouter(config_provider, tts)
        planning_cfg = (aif_cfg.get("planning")
                        if isinstance(aif_cfg.get("planning"), dict) else {})
        max_nodes = max(1, int(planning_cfg.get("max_nodes") or 12))
        learning_cfg = (aif_cfg.get("learning")
                        if isinstance(aif_cfg.get("learning"), dict) else {})
        online_causal = learning_cfg.get("online_causal") is True
        online_deep = learning_cfg.get("online_deep") is True
        online_rl = learning_cfg.get("online_rl") is True
        self.capability_learner = CapabilityLearner(
            self.store.path, online_causal=online_causal)
        self.capability_semantics = CapabilityRegistrySemantics.from_registry(
            self.registry, learner=self.capability_learner)
        self.plan_memory = PlanMemory(self.store.path, embedder=self.embedder)
        self.execution_state = ExecutionState(self.store.path)
        self.unit_of_work = AgentUnitOfWork(self.store.path)
        self._apply_retention(aif_cfg)
        if hasattr(self, "engine"):
            self.engine.task_runtime.unit_of_work = self.unit_of_work
        self.value_model = ValueModel(self.store.path)
        self.learning = LearningLoop(self.store, self.value_model)
        self.world_model = WorldModel(
            self.capability_learner, value_model=self.value_model,
            semantic_learner=self.unified_memory.semantic_learner)
        self.plan_search = PlanSearch(
            PlanPlanner(max_nodes=max_nodes,
                        semantics=self.capability_semantics),
            memory=self.plan_memory,
            samples=max(1, int(planning_cfg.get("samples") or 3)),
            value_model=self.value_model,
            world_model=self.world_model)
        self.cost_tracker = CostTracker.from_config(config)
        self.telemetry = Telemetry(self.store)
        self.planning = PlanService(
            store=PlanStore(self.store.path), search=self.plan_search,
            memory=self.plan_memory, learner=self.learning,
            capability_learner=self.capability_learner,
            capability_semantics=self.capability_semantics,
            events=self.store, execution_state=self.execution_state,
            unit_of_work=self.unit_of_work,
            cost_tracker=self.cost_tracker,
            telemetry=self.telemetry,
            recovery=_plan_node_recovery)
        self.plan_verifier = plan_verifier or CompositeVerifier(
            {}, default=GenericVerifier())
        from .planning.effects import ProbeReconciler, clipboard_probe
        from .planning.reconcile import JournalReconciler
        from .planning.effects import file_probe, text_readback_probe
        probes = {
            "set_clipboard": clipboard_probe(
                lambda: self.engine.tool_executor(
                    "get_clipboard", {}, self.config_provider(), "")),
            "type_text": text_readback_probe(
                lambda: self.engine.tool_executor(
                    "read_focused_app_text", {}, self.config_provider(), "")),
            "create_document": file_probe(
                lambda node: (node.result or {}).get("path", "")
                if isinstance(node.result, dict) else ""),
        }
        self.planning.runtime.reconciler = ProbeReconciler(
            probes,
            JournalReconciler(self.registry.operations, self.plan_verifier))
        self.utility_learner = UtilityLearner(self.store.path)
        self.deep_utility = DeepUtilityBandit(self.store.path)
        rl_cfg = aif_cfg.get("rl") if isinstance(aif_cfg.get("rl"), dict) else {}
        self.offline_rl = DQNPolicy(
            self.store.path,
            hidden=int(rl_cfg.get("hidden") or 64),
            layers=int(rl_cfg.get("layers") or 2),
            learning_rate=float(rl_cfg.get("learning_rate") or 0.001))
        rl_enabled = rl_cfg.get("enabled")
        if rl_enabled is None:
            rl_enabled = True
        if rl_enabled:
            try:
                self.offline_rl.warm_start()
            except Exception:
                rl_enabled = False
        self.cognitive = CognitiveCore(
            self.store.path, user_model=self.unified_memory.user,
            utility_policy=UtilityPolicy(
                learner=self.utility_learner,
                deep=self.deep_utility if online_deep else None,
                rl=self.offline_rl if (rl_enabled and online_rl) else None))
        self.router = ModelRouter()
        self._provider_signature: tuple = ()
        self._lock = threading.RLock()
        self._rebuild_provider(config)
        if self.plan_verifier is not None:
            try:
                self.plan_verifier.default = GenericVerifier()
            except Exception:
                pass
        self.artifacts = ArtifactStore(self.store.path)
        if getattr(self.planning, "store", None) is not None:
            self.planning.store.artifacts = self.artifacts
        artifact_cfg = (config.get("artifacts")
                        if isinstance(config.get("artifacts"), dict) else {})
        if artifact_cfg.get("auto_gc", True) is not False:
            try:
                self.artifacts.gc(
                    max_age_days=float(artifact_cfg.get("max_age_days") or 30),
                    max_count=int(artifact_cfg.get("max_count") or 2000),
                    max_bytes=int(artifact_cfg.get("max_bytes")
                                  or 256 * 1024 * 1024))
            except Exception:
                pass
        self.engine = CognitiveEngine(
            config_provider=config_provider, router=self.router, registry=self.registry,
            store=self.store, device=self.device, memory=self.memory, feedback=self.feedback,
            history_load=history_load, history_save=history_save,
            specs_provider=specs_provider, tool_executor=tool_executor,
            environment_provider=environment_provider,
            prepare_attachments=prepare_attachments,
            user_content_builder=user_content_builder,
            attachment_history_text=attachment_history_text,
            collect_artifacts=collect_artifacts, reply_files=reply_files,
            register_attachments=register_attachments, max_steps=max_steps,
            review_attachment_metadata=review_attachment_metadata,
            approval_target=approval_target, traces=self.traces,
            planning=self.planning, plan_verifier=plan_verifier,
            events=self.store, cognitive=self.cognitive,
            unified_memory=self.unified_memory,
            artifact_store=self.artifacts,
            unit_of_work=self.unit_of_work,
        )
        self.task_runtime = self.engine.task_runtime
        if hasattr(self, "unit_of_work"):
            self.task_runtime.unit_of_work = self.unit_of_work
        self.agent_os = AgentOS(self.store, self.handle_turn,
                                base_dir=self.state_dir)
        self.subagents = SubagentManager(self._run_subagent, max_workers=3)
        replan_cfg = aif_cfg.get("replan") if isinstance(aif_cfg.get("replan"), dict) else {}
        if replan_cfg.get("enabled", True) is not False:
            from .planning.replan import ModelReplanner
            self.replanner = ModelReplanner(
                planner=self.planning.planner,
                provider=lambda: self.router.get(),
                tools=self.registry.specs,
                context=lambda: {
                    "device": self.device.identity.device_id,
                    "terminal": self.device.identity.terminal.value,
                    "environment": self.engine.environment_provider() or {},
                },
                max_nodes=int(replan_cfg.get("max_nodes") or 4),
                allow_side_effects=replan_cfg.get("allow_side_effects") is True,
                side_effect_tools=tuple(
                    str(item) for item in replan_cfg.get("side_effect_tools") or ()
                    if str(item)),
            )
            self.planning.runtime.replanner = self.replanner
        else:
            self.replanner = None
        self._build_platform(config)

    # ------------------------------------------------------------------
    # Provider lifecycle
    # ------------------------------------------------------------------
    def _provider_signature_for(self, config: Mapping[str, Any]) -> tuple:
        return (
            str(config.get("base_url") or ""), str(config.get("api_style") or "chat"),
            str(config.get("model") or ""), str(config.get("api_key") or "")[:12],
            str(config.get("timeout") or 120), str(config.get("provider") or ""),
            repr(config.get("deepseek") or {}),
        )

    def _rebuild_provider(self, config: Mapping[str, Any]) -> None:
        signature = self._provider_signature_for(config)
        if signature == self._provider_signature:
            return
        provider = build_provider(config)
        router = ModelRouter()
        router.add("primary", provider, primary=True)
        router.add_factory(
            "primary", lambda model: build_provider(config, model=model))
        fallback = config.get("fallback") if isinstance(config.get("fallback"), dict) else {}
        if fallback.get("enabled") and fallback.get("base_url"):
            fallback_overrides = {
                "base_url": str(fallback.get("base_url")),
                "api_key": str(fallback.get("api_key") or ""),
                "model": str(fallback.get("model") or ""),
                "api_style": str(fallback.get("api_style") or ""),
                "timeout": int(fallback.get("timeout") or 0) or None,
            }
            router.add("fallback", build_provider(config, **fallback_overrides))
            router.add_factory(
                "fallback",
                lambda model: build_provider(config,
                                             **{**fallback_overrides,
                                                "model": model}))
        with self._lock:
            self.router = router
            if hasattr(self, "engine"):
                self.engine.router = router
            self._provider_signature = signature

    def register_provider(self, name: str, provider: Any, *,
                          factory: Callable[[str], Any] | None = None,
                          primary: bool = False) -> None:
        """Register an injected provider and optional model factory."""
        self.router.add(str(name), provider, primary=primary)
        if factory is not None:
            self.router.add_factory(str(name), factory)

    def provider(self, name: str = "primary"):
        provider = self.router.get(name)
        if provider is None:
            raise ProviderError("没有可用的模型供应商")
        return provider

    def refresh(self) -> None:
        """Rebuild the provider router after a config change outside a turn."""
        self._rebuild_provider(self.config_provider())

    # ------------------------------------------------------------------
    # Platform
    # ------------------------------------------------------------------
    def _build_platform(self, config: Mapping[str, Any]):
        platform = CompositePlatform()
        if os.name == "posix":
            platform.add(LinuxWaylandPlatform())
        cc = config.get("computer_control") if isinstance(config.get("computer_control"), dict) else {}
        serial = str(cc.get("adb_serial") or "")
        if cc.get("allow_android", True):
            platform.add(AndroidPlatform(serial=serial))
        self.platform = platform

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def handle_turn(self, request: TurnRequest) -> TurnResult:
        with trace_scope():
            config = self.config_provider()
            self._rebuild_provider(config)
            return self.engine.handle_turn(request)

    def handle_event(self, value: Mapping[str, Any] | InputEvent) -> TurnResult:
        event = value if isinstance(value, InputEvent) else InputEvent.from_dict(value)
        config = self.config_provider()
        self._rebuild_provider(config)
        session_id = self.device.ensure_session(event.session_id)
        event.session_id = session_id
        event.device_id = event.device_id or self.device.identity.device_id
        self.store.append_event(event)
        text = ""
        payload = event.payload
        if payload is not None:
            text = str(getattr(payload, "transcript", "") or getattr(payload, "text", "") or "")
        if text:
            modality = (Modality.VOICE if event.modality is Modality.VOICE else Modality.KEYBOARD)
            request = TurnRequest(message=text, session_id=session_id,
                                  modality=modality, device_id=event.device_id,
                                  options={"aip_event_id": event.event_id})
            return self.handle_turn(request)
        # Non-text events are interpreted to an Intent/Plan but never executed
        # implicitly; an intent consumer (terminal adapter) decides what to do.
        environment = self.engine.environment_provider() or {}
        context = build_context(session_id, event.device_id, environment=environment)
        observation = Observation(events=[event], modalities=[event.modality],
                                  text="", confidence=event.confidence, primary=event)
        intent = self.engine.intent_runtime.interpret(observation, context)
        plan = self.engine.planner.plan(intent, context)
        self.store.save_intent(session_id, event.event_id, intent)
        return TurnResult(reply="", session_id=session_id, intent=intent, plan=plan,
                          observation=observation)

    def resume_task(self, task_id: str, confirmed: bool = True,
                    retry_uncertain: bool = False, approval_id: str = "") -> TurnResult:
        with trace_scope():
            self._rebuild_provider(self.config_provider())
            return self.engine.resume_task(task_id, confirmed=confirmed,
                                           retry_uncertain=retry_uncertain,
                                           approval_id=approval_id)

    def cancel_task(self, task_id: str) -> bool:
        return self.engine.cancel_task(task_id)

    def submit_surface_action(self, name: str, arguments: dict, *, operation_id: str = "") -> dict:
        """Start a one-step task so a surface can return a bound approval."""
        if name not in ("app_task", "android_semantic"):
            return {"ok": False, "error": "不支持的应用操作"}
        return self.submit_action(name, arguments, operation_id=operation_id,
                                  prefix="surface")

    def submit_action(self, name: str, arguments: dict, *,
                      operation_id: str = "", goal: str = "",
                      prefix: str = "action") -> dict:
        """Run one surface action through the same typed plan runtime."""
        task_id = (f"{prefix}-{OperationJournal.arguments_hash({'id': operation_id})}"
                   if operation_id else new_id("task"))
        with self.store.task_owner(task_id) as owned:
            if not owned:
                return {"ok": False, "error": "操作仍在执行中",
                        "task_id": task_id, "task_status": TaskStatus.RUNNING.value}
            return self._submit_action_owned(task_id, name, arguments,
                                             operation_id=operation_id, goal=goal)

    def _submit_action_owned(self, task_id: str, name: str, arguments: dict, *,
                             operation_id: str, goal: str) -> dict:
        existing = self.store.get_task(task_id)
        if existing is not None:
            stored_steps = (existing.get("plan") or {}).get("steps") or []
            if (len(stored_steps) != 1
                    or stored_steps[0].get("capability") != name
                    or stored_steps[0].get("arguments") != arguments):
                return {"ok": False, "error": "操作标识已用于不同的请求"}
            task = _read_task_state(existing)
            if task.status in (TaskStatus.SUCCEEDED, TaskStatus.FAILED,
                               TaskStatus.CANCELLED,
                               TaskStatus.WAITING_CONFIRMATION,
                               TaskStatus.PAUSED):
                return self._surface_task_payload(task)
            if task.status is TaskStatus.PLANNING and task.plan:
                return self._run_standalone_action(task)
            return {"ok": False, "error": "操作仍在执行中",
                    "task_id": task_id, "task_status": task.status.value}
        if operation_id and self.registry.operations.get(operation_id) is not None:
            return {"ok": False, "error": "旧版操作标识已存在，请检查操作结果"}

        task = Task(task_id=task_id, session_id="interaction",
                    device_id=self.device.identity.device_id,
                    goal=str(goal or arguments.get("goal") or name),
                    status=TaskStatus.PLANNING,
                    meta={"trace_id": current_trace(), "standalone_action": True})
        risk = TOOL_RISK.get(name, protocol.RiskLevel.LOW)
        plan = ActionPlan(task_id=task_id, goal=task.goal, direct=True,
                          steps=[ActionStep(
                              step_id="action", capability=name,
                              arguments=arguments, risk=risk,
                              requires_confirmation=risk is protocol.RiskLevel.HIGH)])
        task.plan = plan
        self.store.create_task(task, replace=False)
        return self._run_standalone_action(task)

    def _run_standalone_action(self, task: Task) -> dict:
        step = task.plan.steps[0]
        task_plan = TaskPlan(
            plan_id="surface_" + uuid.uuid4().hex[:16],
            task_id=task.task_id, goal=task.goal,
            nodes=[PlanNode(
                id=step.step_id, goal=task.goal, kind=NodeKind.ACT,
                capability=step.capability, arguments=dict(step.arguments),
                resources=("surface",),
                budget=Budget(max_steps=1, max_seconds=120),
                metadata={"risk": step.risk.value,
                          "requires_confirmation": step.requires_confirmation},
            )],
        )
        result = self.engine.run_action_plan(task, task_plan)
        return (self._surface_task_payload(result.task) if result.task
                else {"ok": False, "error": result.reply, "task_id": task.task_id,
                      "task_status": result.task_status})

    @staticmethod
    def _surface_task_payload(task: Task) -> dict:
        step = task.plan.steps[0] if task.plan and task.plan.steps else None
        raw = step.result if step is not None else {}
        output = (raw.get("output") if isinstance(raw, Mapping)
                  and "output" in raw else raw)
        payload = dict(output) if isinstance(output, Mapping) else {"output": output}
        payload.update({
            "ok": task.status is TaskStatus.SUCCEEDED,
            "output": output,
            "error": task.error or (step.error if step is not None else ""),
            "requires_confirmation": task.status is TaskStatus.WAITING_CONFIRMATION,
            "task_id": task.task_id,
            "task_status": task.status.value,
            "plan_status": (task.result or {}).get("status", ""),
            "approval": task.meta.get("approval"),
        })
        return payload

    def status(self) -> dict:
        config = self.config_provider()
        return {
            "version": protocol.AIP_VERSION,
            "device": {
                "device_id": self.device.identity.device_id,
                "name": self.device.identity.name,
                "terminal": self.device.identity.terminal.value,
                "platform": self.device.identity.platform,
            },
            "state": self.engine.intent_runtime.machine.state,
            "providers": self.router.capabilities(),
            "capabilities": self.registry.names(),
            "platform": {"adapters": [a.id() for a in self.platform.adapters()]},
            "store": self.store.stats(),
            "planning": {
                "memory": self.plan_memory.stats(),
                "recent": self.planning.list(limit=5),
            },
            "learning": self.learning.snapshot(),
            "events": self.store.count_agent_events(),
            "config": {
                "aif": config.get("aif"),
                "deepseek": config.get("deepseek"),
            },
        }

    def _apply_retention(self, aif_cfg: Mapping[str, Any]) -> None:
        cfg = (aif_cfg.get("retention")
               if isinstance(aif_cfg.get("retention"), Mapping) else {})
        if cfg.get("enabled") is False:
            return
        try:
            self.execution_state.prune(
                max_age_days=float(cfg.get("execution_days") or 90),
                max_count=int(cfg.get("execution_max") or 20000))
            self.store.prune_agent_events(
                max_age_days=float(cfg.get("event_days") or 90),
                max_count=int(cfg.get("event_max") or 100000))
            self.traces.prune(
                max_age_days=float(cfg.get("trace_days") or 30),
                max_count=int(cfg.get("trace_max") or 100000))
        except Exception as error:
            print(f"[clavis-agent] retention failed: {error}", flush=True)

    # ------------------------------------------------------------------
    # Typed planning
    # ------------------------------------------------------------------
    def plan_task(self, goal: str, *, provider: Any | None = None,
                  tools: Any = None, context: Mapping[str, Any] | None = None):
        return self.planning.plan(goal, provider=provider, tools=tools,
                                  context=context)

    def run_plan(self, plan, execute, *, cancellation=None, persist: bool = True):
        return self.planning.run(plan, execute, cancellation=cancellation,
                                 persist=persist)

    def resume_plan(self, plan_id: str, execute, *, cancellation=None,
                    replay_uncertain: bool = False):
        return self.planning.resume(plan_id, execute,
                                    cancellation=cancellation,
                                    replay_uncertain=replay_uncertain)

    def replay_run(self, run_id: str) -> dict[str, Any] | None:
        return self.execution_state.replay(run_id)

    def fork_run(self, run_id: str, *, task_id: str = "",
                 persist: bool = True) -> dict[str, Any] | None:
        plan = self.execution_state.fork_plan(run_id, task_id=task_id)
        if plan is None:
            return None
        if persist:
            self.unit_of_work.save_plan(PlanRun(
                plan=plan, status=PlanStatus.CREATED))
        return {"plan": plan.as_dict(), "persisted": bool(persist)}

    def list_devices(self) -> list[dict]:
        return self.store.list_devices()

    def list_tasks(self, session_id: str = "", limit: int = 50) -> list[dict]:
        return self.store.list_tasks(session_id=session_id, limit=limit)

    def get_task(self, task_id: str) -> dict | None:
        return self.store.get_task(task_id)

    def tasks(self) -> list[dict]:
        return self.store.list_tasks(limit=100)

    def recall(self, query: str, session_id: str = "", limit: int = 8) -> list[dict]:
        return [hit.__dict__ for hit in self.memory.recall(query, session_id=session_id, limit=limit)]

    # -- DeepSeek 2026 app APIs -----------------------------------------
    def search(self, query: str, *, count: int = 10, need_content: bool = False,
               ori_question: str = "") -> dict:
        return self.provider().search(query, count=count, need_content=need_content,
                                      ori_question=ori_question)

    def fetch(self, url: str) -> dict:
        return self.provider().fetch(url)

    def ocr(self, path: str, purpose: str = "text_recognition") -> dict:
        return self.provider().ocr(path, purpose=purpose)

    def asr(self, path: str) -> dict:
        return self.provider().asr(path)

    def tts(self, text: str, voice_id: str = "stella", out_path: str = "") -> dict:
        return self.provider().tts(text, voice_id=voice_id, out_path=out_path)

    def upload_file(self, path: str, purpose: str = "user_data") -> dict:
        return self.provider().upload_file(path, purpose=purpose)

    def list_files(self, purpose: str = "", limit: int = 50) -> dict:
        return self.provider().list_files(purpose=purpose, limit=limit)

    def delete_file(self, file_id: str) -> dict:
        return self.provider().delete_file(file_id)

    def delegate_subagents(self, goal: str, raw_specs: Any, *,
                           parent_session: str = "",
                           cancellation: Any = None) -> dict:
        if ":sub:" in str(parent_session or ""):
            return {"ok": False, "error": "嵌套子代理委派已禁用",
                    "output": {"results": [], "total": 0}}
        specs = []
        for item in raw_specs or ():
            if not isinstance(item, dict):
                continue
            definition = None
            agent_os = getattr(self, "agent_os", None)
            if agent_os is not None:
                name = str(item.get("name") or "")
                definition = agent_os.registry.get(name)
                if definition is None and name:
                    definition = next(
                        (agent for agent in agent_os.registry.list(limit=1000)
                         if agent.name == name), None)
            if definition is not None:
                if not definition.enabled:
                    return {"ok": False,
                            "error": f"子代理已停用：{definition.name}",
                            "output": {"results": [], "total": 0}}
                if not definition.has("enable_call_as_tool"):
                    return {"ok": False,
                            "error": f"子代理不允许作为工具调用：{definition.name}",
                            "output": {"results": [], "total": 0}}
                merged = dict(item)
                merged["metadata"] = dict(merged.get("metadata") or {})
                merged["metadata"]["max_agent_depth"] = definition.max_agent_depth
                if not merged.get("system"):
                    merged["system"] = definition.effective_system_prompt()
                if not merged.get("tools") and definition.tools_allowlist:
                    merged["tools"] = list(definition.tools_allowlist)
                merged.setdefault("max_steps", definition.max_iterations)
                if definition.llm.model_id:
                    merged.setdefault("model", definition.llm.model_id)
                spec = SubagentSpec.from_dict(merged)
                denied = set(definition.tools_denylist)
                spec = replace(spec, tools=tuple(
                    tool for tool in spec.tools if tool not in denied
                    and definition.allows_tool(tool)))
                specs.append(spec)
            else:
                spec = SubagentSpec.from_dict(item)
                spec.metadata.setdefault("max_agent_depth", 1)
                specs.append(spec)
        if not specs:
            return {"ok": False, "error": "至少需要一个有效 subagent",
                    "output": {"results": [], "total": 0}}
        results = self.subagents.run_many(
            specs, str(goal or ""), parent_session=parent_session,
            cancellation=cancellation)
        usage: dict[str, Any] = {}
        for result in results:
            for key, value in (result.usage or {}).items():
                if isinstance(value, (int, float)):
                    usage[key] = usage.get(key, 0) + value
                else:
                    usage.setdefault(key, value)
        payload = [item.as_dict() for item in results]
        pending_approvals = [
            {"name": item.name, "session_id": item.session_id,
             "child_task_id": item.child_task_id,
             "approval": dict(item.approval)}
            for item in results if item.approval is not None
        ]
        ok = bool(results) and all(item.ok for item in results)
        error = "" if ok else next(
            (item.error for item in results if item.error), "subagent failed")
        if pending_approvals:
            ok = False
            error = error or "子代理有步骤需要用户确认"
        return {"ok": ok, "error": error,
                "output": {"results": payload, "total": len(payload),
                           "usage": usage,
                           "pending_approvals": pending_approvals}}

    def _run_subagent(self, spec: SubagentSpec, goal: str,
                      session_id: str, cancellation: Any = None) -> dict:
        depth = int(spec.metadata.get("max_agent_depth", 1) or 0)
        options = {
            "cancellation": cancellation,
            "max_agent_depth": max(0, depth - 1),
            "tool_allowlist": list(spec.tools),
            "subagent": {
                "name": spec.name, "system": spec.system,
                "max_steps": spec.max_steps,
                "max_seconds": spec.max_seconds,
                "provider": spec.provider,
                "model": spec.model,
            },
            "model": spec.model,
            "prefer_provider": spec.provider,
        }
        result = self.handle_turn(TurnRequest(
            message=goal, session_id=session_id, options=options))
        task = result.task
        payload = (task.result or {}) if task is not None else {}
        plan = payload.get("plan") if isinstance(payload.get("plan"), Mapping) else {}
        inner = plan.get("plan") if isinstance(plan.get("plan"), Mapping) else plan
        tools = [str(node.get("capability") or "")
                 for node in (inner or {}).get("nodes") or ()
                 if isinstance(node, Mapping) and node.get("capability")]
        tools.extend(str(item.get("name") or "")
                     for item in payload.get("trace") or ()
                     if isinstance(item, Mapping) and item.get("name"))
        output = {
            "ok": result.task_status == "succeeded",
            "status": result.task_status,
            "reply": result.reply,
            "tools": list(dict.fromkeys(tool for tool in tools if tool)),
            "usage": dict(result.usage or {}),
        }
        if task is not None and result.task_status == "waiting_confirmation":
            proof = task.meta.get("approval")
            if isinstance(proof, Mapping):
                output["approval"] = dict(proof)
                output["child_task_id"] = task.task_id
                output["approval_step"] = dict(
                    task.meta.get("plan_approval_step") or {})
        return output

    def register_effect_probe(self, capability: str, probe: Any) -> None:
        reconciler = getattr(self.planning.runtime, "reconciler", None)
        probes = getattr(reconciler, "probes", None)
        if isinstance(probes, dict):
            probes[str(capability)] = probe

    def delete_task(self, task_id: str, *, purge_session: bool = False) -> bool:
        task_id = str(task_id or "")
        if not task_id:
            return False
        try:
            for plan in self.planning.store.list(limit=10000):
                if str(plan.get("task_id") or "") == task_id:
                    self.planning.store.delete(str(plan.get("plan_id") or ""))
        except Exception:
            pass
        try:
            self.artifacts.release_owner("task", task_id)
        except Exception:
            pass
        return self.store.delete_task(task_id, purge_session=purge_session)

    def close(self) -> None:
        self.store.close()


def _plan_node_recovery(node, error: str):
    """Use planner-provided fallback capabilities for complex plans."""
    fallback = node.metadata.get("fallback_capability")
    if isinstance(fallback, str) and fallback.strip():
        return fallback.strip()
    alternatives = node.metadata.get("fallback_capabilities")
    if isinstance(alternatives, (list, tuple)):
        for item in alternatives:
            if isinstance(item, str) and item.strip():
                return item.strip()
    return None


def _read_task_state(data: dict) -> Task:
    from .planning.action_runtime import ActionPlanRuntime
    return ActionPlanRuntime._read_task(data)


def build_runtime(**kwargs) -> AIFRuntime:
    return AIFRuntime(**kwargs)
