from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from aif.adapters import Verification
from aif.artifacts import ArtifactStore
from aif.capability import (
    Capability, CapabilityRegistry, ExecutionResult, PermissionPolicy,
)
from aif.cognitive.base import ModelReply, ProviderCapabilities, ToolCall
from aif.cognitive.engine import CognitiveEngine, TurnRequest
from aif.cognitive.router import ModelRouter
from aif.cognitive.turn_plan import TurnPlanCompiler
from aif.device import DeviceFabric
from aif.events import EventStore
from aif.feedback import FeedbackRouter
from aif.memory import ContextGraph
from aif.memory_hub import MemoryHub
from aif.operations import OperationJournal
from aif.planning import (
    Budget, CapabilityPlanExecutor, PlanMemory, PlanNode, PlanPlanner,
    PlanRun, PlanRuntime, PlanSearch, PlanService, PlanStatus, PlanStore,
    PlanUnavailable, Postcondition, TaskPlan, NodeKind,
)
from aif.protocol import (
    ActionPlan, ActionStep, Intent, IntentKind, TaskStatus, TerminalKind,
)
from aif.runtime import AIFRuntime


class TextProvider:
    name = "text"
    style = "chat"

    def __init__(self):
        self.calls = 0

    def capabilities(self):
        return ProviderCapabilities(styles=["chat"])

    def complete(self, request):
        self.calls += 1
        return ModelReply(text="hello")


class PlanJSONProvider(TextProvider):
    def complete(self, request):
        self.calls += 1
        return ModelReply(text=json.dumps({
            "plan_id": "verified", "goal": "echo then verify",
            "nodes": [{
                "id": "n1", "kind": "act", "goal": "echo",
                "capability": "echo", "arguments": {"x": 1},
                "verify": [{"kind": "text", "expected": "ok"}],
            }],
        }))


class FailingVerifier:
    def verify(self, node, result, context):
        return Verification.fail("postcondition not satisfied")


class EntryPointLifecycleTests(unittest.TestCase):
    def make_runtime(self, tool):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.history = {}
        runtime = AIFRuntime(
            config_provider=lambda: {"computer_control": {
                "enabled": True, "allow_audio": True, "allow_android": True}},
            state_dir=temp.name,
            history_load=lambda sid: self.history.get(sid, []),
            history_save=lambda sid, messages: self.history.__setitem__(sid, messages),
            specs_provider=lambda *_: [
                {"function": {"name": name, "parameters": {"type": "object"}}}
                for name in ("set_audio_volume", "app_task")],
            tool_executor=tool, environment_provider=dict,
            prepare_attachments=lambda _: [],
            user_content_builder=lambda message, *_: message,
            attachment_history_text=lambda message, _: message,
            collect_artifacts=lambda *_: [], reply_files=lambda *_: [],
        )
        self.addCleanup(runtime.close)
        return runtime

    def test_chat_and_surface_preserve_uncertain_without_replay(self):
        calls, bindings = [], []
        holder = {}

        def tool(name, args, config, session):
            runtime = holder["runtime"]
            running = runtime.store.list_tasks(statuses=[TaskStatus.RUNNING.value])
            bindings.append(running[0]["meta"].get("plan_run_id"))
            calls.append(name)
            raise TimeoutError("device result missing")

        runtime = holder["runtime"] = self.make_runtime(tool)
        chat = runtime.handle_turn(TurnRequest("把音量调到 30%", session_id="chat"))
        args = {"goal": "change state", "backend": "desktop"}
        surface = runtime.submit_surface_action("app_task", args, operation_id="same")
        self.assertEqual(chat.task_status, "paused")
        self.assertEqual(surface["task_status"], chat.task_status)
        self.assertEqual(surface["plan_status"], "uncertain")
        self.assertTrue(all(bindings))
        for task_id in (chat.task.task_id, surface["task_id"]):
            result = runtime.resume_task(task_id, retry_uncertain=True)
            self.assertEqual(result.task.result["status"], "uncertain")
            self.assertEqual(result.task_status, "paused")
        self.assertEqual(runtime.submit_surface_action("app_task", args, operation_id="same"),
                         surface)
        self.assertEqual(calls, ["set_audio_volume", "app_task"])
        self.assertNotIn("interaction", self.history)

    def test_surface_approval_uses_bound_resume(self):
        calls = []

        def tool(name, args, config, session):
            calls.append(args["confirm"])
            return ({"ok": True, "output": {"applied": True}} if args["confirm"]
                    else {"ok": False, "requires_confirmation": True})

        runtime = self.make_runtime(tool)
        pending = runtime.submit_surface_action("app_task", {"goal": "confirm action"},
                                                operation_id="approval")
        task_id = pending["task_id"]
        self.assertTrue(pending["requires_confirmation"])
        self.assertEqual(runtime.resume_task(task_id).task_status, "waiting_confirmation")
        result = runtime.resume_task(task_id, approval_id=pending["approval"]["id"])
        self.assertEqual(result.task_status, "succeeded")
        self.assertEqual(result.task.error, "")
        self.assertEqual(calls, [False, True])
        self.assertNotIn("interaction", self.history)

    def test_cancel_does_not_erase_the_unknown_outcome_of_running_action(self):
        started, release = threading.Event(), threading.Event()

        def tool(*_):
            started.set()
            release.wait(3)
            raise TimeoutError("device result missing")

        runtime = self.make_runtime(tool)
        outcomes = []
        thread = threading.Thread(target=lambda: outcomes.append(
            runtime.submit_surface_action("app_task", {"goal": "waiting action"})))
        thread.start()
        try:
            self.assertTrue(started.wait(2))
            task = runtime.store.list_tasks(statuses=["running"])[0]
            self.assertTrue(runtime.cancel_task(task["task_id"]))
        finally:
            release.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(outcomes[0]["task_status"], "paused")
        self.assertEqual(outcomes[0]["plan_status"], "uncertain")


class UnifiedRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = EventStore(Path(self.temp.name) / "aif.sqlite3")
        self.device = DeviceFabric(self.store, self.temp.name,
                                   terminal=TerminalKind.DESKTOP)
        self.history = {}

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def make_engine(self, provider, *, config=None, planning=None,
                    verifier=None):
        config = config or {
            "system_prompt": "", "max_tokens": 64, "temperature": 0.2,
            "computer_control": {"enabled": True, "allow_audio": True},
        }
        router = ModelRouter()
        router.add("fake", provider, primary=True)
        registry = CapabilityRegistry(PermissionPolicy(lambda: config),
                                      self.store)
        calls = []

        def executor(name, arguments, cfg, sid):
            calls.append((name, arguments))
            return {"ok": True, "output": {"name": name, **arguments}}

        engine = CognitiveEngine(
            config_provider=lambda: config, router=router, registry=registry,
            store=self.store, device=self.device,
            memory=ContextGraph(self.store),
            feedback=FeedbackRouter(lambda: config),
            history_load=lambda sid: list(self.history.get(sid, [])),
            history_save=lambda sid, messages: self.history.__setitem__(
                sid, list(messages)),
            specs_provider=lambda cfg, sid: [
                {"type": "function", "function": {
                    "name": "set_audio_volume", "description": "volume",
                    "parameters": {"type": "object"}}},
                {"type": "function", "function": {
                    "name": "echo", "description": "echo",
                    "parameters": {"type": "object"}}}],
            tool_executor=executor, environment_provider=lambda: {},
            prepare_attachments=lambda attachments: [],
            user_content_builder=lambda message, prepared, style: message,
            attachment_history_text=lambda message, prepared: message,
            collect_artifacts=lambda result, seen: [],
            reply_files=lambda text, artifacts: [],
            planning=planning, plan_verifier=verifier,
        )
        registry.register(Capability(
            "echo", handler=lambda args, sid: {"ok": True, "output": args}))
        return engine, calls

    def test_chat_is_a_respond_node(self):
        provider = TextProvider()
        engine, calls = self.make_engine(provider)
        result = engine.handle_turn(TurnRequest(message="你好", session_id="s"))
        self.assertEqual(result.reply, "hello")
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(result.task.meta["execution_mode"], "plan")
        nodes = result.task.meta["task_plan"]["nodes"]
        self.assertEqual(nodes[0]["kind"], "respond")
        self.assertEqual(calls, [])
        self.assertFalse(hasattr(engine, "_run_react"))
        self.assertFalse(hasattr(engine, "_run_planned"))

    def test_direct_command_is_an_act_node(self):
        provider = TextProvider()
        engine, calls = self.make_engine(provider)
        result = engine.handle_turn(TurnRequest(
            message="把音量调到 30%", session_id="s"))
        self.assertEqual(provider.calls, 0)
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        nodes = result.task.meta["task_plan"]["nodes"]
        self.assertEqual(nodes[0]["kind"], "act")
        self.assertEqual(calls[0][0], "set_audio_volume")

    def test_subagent_tool_allowlist_filters_catalog_and_execution(self):
        class ToolProvider(TextProvider):
            def __init__(self):
                super().__init__()
                self.seen_tools = []
                self.round = 0
            def complete(self, request):
                self.round += 1
                self.seen_tools = [item["function"]["name"]
                                   for item in request.tools]
                if self.round == 1:
                    return ModelReply(tool_calls=[
                        ToolCall("a", "echo", {"x": 1}),
                        ToolCall("b", "set_audio_volume", {"volume": 90}),
                    ])
                return ModelReply(text="done")

        provider = ToolProvider()
        engine, calls = self.make_engine(provider)
        result = engine.handle_turn(TurnRequest(
            message="do it", session_id="s",
            options={"tool_allowlist": ["echo"]}))
        self.assertEqual(result.task_status, "succeeded")
        self.assertEqual(provider.seen_tools, ["echo"])
        self.assertEqual(calls, [("echo", {"x": 1})])

    def test_large_tool_output_is_replaced_by_artifact_reference(self):
        engine, _ = self.make_engine(TextProvider())
        engine.artifacts = ArtifactStore(self.store.path)
        result = ExecutionResult(True, output={"text": "x" * 20_000})
        compacted = engine._compact_tool_result(
            result, "web_search", "s", "t",
            {"context": {"artifact_threshold": 100}})
        artifact_id = compacted.output["artifact_id"]
        self.assertTrue(artifact_id.startswith("art_"))
        self.assertTrue(compacted.output["truncated"] is False)
        self.assertEqual(compacted.meta["artifact_id"], artifact_id)
        stored = engine.artifacts.get(artifact_id)
        self.assertIn("x" * 100, stored["text"])

    def test_stream_callback_receives_tool_events(self):
        class ToolProvider(TextProvider):
            def __init__(self):
                super().__init__()
                self.round = 0
            def complete(self, request):
                self.round += 1
                if self.round == 1:
                    return ModelReply(tool_calls=[
                        ToolCall("c1", "echo", {"x": 1})])
                return ModelReply(text="done")

        events = []
        engine, _ = self.make_engine(ToolProvider())
        result = engine.handle_turn(TurnRequest(
            message="do it", session_id="stream-tools",
            options={"stream_callback": events.append}))
        self.assertEqual(result.task_status, "succeeded")
        kinds = [item.get("type") for item in events]
        self.assertIn("tool_start", kinds)
        self.assertIn("tool_result", kinds)
        self.assertEqual(events[-1].get("name"), "echo")

    def test_agent_batch_stops_when_an_effect_is_uncertain(self):
        class BatchProvider(TextProvider):
            def complete(self, request):
                self.calls += 1
                return ModelReply(tool_calls=[
                    ToolCall("first", "set_audio_volume", {"volume": 30}),
                    ToolCall("second", "echo", {"x": 1}),
                ])

        provider = BatchProvider()
        engine, calls = self.make_engine(provider)
        engine.registry.operations = OperationJournal(self.store.path)

        def tool(name, arguments, config, session_id):
            calls.append(name)
            raise TimeoutError("device outcome missing")

        engine.tool_executor = tool
        turn = engine.handle_turn(TurnRequest(message="处理这个任务", session_id="s",
                                              options={"force_model": True}))
        self.assertEqual(turn.task_status, TaskStatus.PAUSED.value)
        self.assertEqual(turn.task.result["status"], "uncertain")
        self.assertEqual(calls, ["set_audio_volume"])
        resumed = engine.resume_task(turn.task.task_id, retry_uncertain=True)
        self.assertEqual(resumed.task_status, TaskStatus.PAUSED.value)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(calls, ["set_audio_volume"])

    def test_conversation_and_plan_memory_share_one_table(self):
        graph = ContextGraph(self.store)
        graph.remember_turn("s", "请记住：我喜欢深色主题。")
        plan = TaskPlan("p", "打开浏览器", [
            PlanNode("n", "打开浏览器", capability="open_url")])
        PlanMemory(self.store.path).remember(
            plan, PlanRun(plan=plan, status=PlanStatus.SUCCEEDED,
                          started_at=1.0, finished_at=1.1))
        hub = MemoryHub(self.store.path)
        self.assertGreaterEqual(hub.count("context"), 1)
        self.assertEqual(hub.count("plan"), 1)
        self.assertGreaterEqual(hub.count(), 2)

    def test_legacy_memory_table_is_migrated(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "legacy.sqlite3"
            store = EventStore(path)
            store._conn.execute(
                "INSERT INTO memories(memory_id,session_id,kind,key,value,meta,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                ("mem_old", "s", "fact", "legacy", "旧记忆", "{}", 1.0, 1.0))
            store._conn.commit()
            store.close()
            hub = MemoryHub(path)
            hits = hub.search("旧记忆", namespaces=("context",))
            self.assertTrue(hits)
            self.assertEqual(hits[0].value, "旧记忆")

    def test_plan_first_uses_adapter_verifier(self):
        config = {
            "system_prompt": "", "max_tokens": 64,
            "computer_control": {"enabled": True},
            "aif": {"execution": {"mode": "plan"},
                    "planning": {"samples": 1}},
        }
        planning = PlanService(
            store=PlanStore(Path(self.temp.name) / "plans.sqlite3"),
            search=PlanSearch(PlanPlanner(), samples=1))
        engine, calls = self.make_engine(
            PlanJSONProvider(), config=config, planning=planning,
            verifier=FailingVerifier())
        result = engine.handle_turn(TurnRequest(
            message="打开测试应用", session_id="s",
            options={"force_model": True}))
        self.assertEqual(result.task.status, TaskStatus.FAILED)
        self.assertIn("postcondition not satisfied", result.reply)
        self.assertEqual(calls, [("echo", {"x": 1})])


class SearchFallbackTests(unittest.TestCase):
    def test_all_invalid_candidates_are_unavailable(self):
        class Planner:
            max_nodes = 12

            def plan(self, goal, **kwargs):
                return TaskPlan("bad", goal, [
                    PlanNode("bad", goal, capability="missing")])

        search = PlanSearch(Planner(), samples=3)
        with self.assertRaises(PlanUnavailable):
            search.search("g", tools=[{"function": {"name": "echo"}}])
        self.assertEqual(search.last_error,
                         "all plan candidates failed validation")


class PlanIdentityTests(unittest.TestCase):
    def test_compiler_freshens_planner_candidate_id(self):
        class Planning:
            def plan(self, goal, **kwargs):
                return TaskPlan("p1", goal, [
                    PlanNode("n1", goal, capability="echo")])

        compiler = TurnPlanCompiler()
        plan = compiler.compile(
            goal="do it",
            intent=Intent(kind=IntentKind.OPEN_APP, confidence=1.0,
                          utterance="do it", source="test", needs_plan=True),
            action_plan=ActionPlan(goal="do it"), prepared=[],
            force_model=True, planning=Planning(), provider=object(),
            tools=[{"function": {"name": "echo"}}], use_planner=True)
        self.assertNotEqual(plan.plan_id, "p1")
        self.assertEqual(plan.nodes[0].capability, "echo")

    def test_multi_clause_goal_bypasses_single_step_direct_plan(self):
        called = []

        class Planning:
            def plan(self, goal, **kwargs):
                called.append(goal)
                return TaskPlan("multi", goal, [
                    PlanNode("clip", "read clipboard", capability="get_clipboard"),
                    PlanNode("windows", "list windows", capability="list_windows",
                             depends_on=("clip",)),
                ])

        action_plan = ActionPlan(goal="读取剪贴板，然后列出当前窗口", direct=True, steps=[
            ActionStep(step_id="clip", capability="get_clipboard")])
        plan = TurnPlanCompiler().compile(
            goal="读取剪贴板，然后列出当前窗口",
            intent=Intent(kind=IntentKind.CLIPBOARD, confidence=1.0,
                          utterance="读取剪贴板，然后列出当前窗口",
                          source="test", needs_plan=True, slots={"action": "read"}),
            action_plan=action_plan, prepared=[], force_model=False,
            planning=Planning(), provider=object(),
            tools=[{"function": {"name": "get_clipboard"}},
                   {"function": {"name": "list_windows"}}],
            use_planner=True)
        self.assertTrue(called)
        self.assertEqual([node.capability for node in plan.nodes],
                         ["get_clipboard", "list_windows"])

    def test_multi_clause_android_goal_uses_planner(self):
        called = []

        class Planning:
            def plan(self, goal, **kwargs):
                called.append(goal)
                return TaskPlan("android-multi", goal, [
                    PlanNode("activity", "activity",
                             capability="android_current_activity"),
                    PlanNode("apps", "apps", capability="android_list_apps",
                             depends_on=("activity",)),
                ])

        plan = TurnPlanCompiler().compile(
            goal="查看安卓当前应用，然后打开设置",
            intent=Intent(kind=IntentKind.ANDROID_ACTION, confidence=1.0,
                          utterance="查看安卓当前应用，然后打开设置",
                          source="test", needs_plan=True,
                          slots={"action": "inspect"}),
            action_plan=ActionPlan(goal="查看安卓当前应用"), prepared=[],
            force_model=False, planning=Planning(), provider=object(),
            tools=[{"function": {"name": "android_current_activity"}},
                   {"function": {"name": "android_list_apps"}}],
            use_planner=True)
        self.assertTrue(called)
        self.assertEqual([node.capability for node in plan.nodes],
                         ["android_current_activity", "android_list_apps"])

    def test_list_windows_uses_deterministic_observation(self):
        plan = TurnPlanCompiler().compile(
            goal="列出当前打开的窗口",
            intent=Intent(kind=IntentKind.CHAT, confidence=0.5,
                          utterance="列出当前打开的窗口", source="test",
                          needs_plan=False),
            action_plan=ActionPlan(goal="列出当前打开的窗口"), prepared=[],
            force_model=False, planning=None, provider=object(),
            tools=[{"function": {"name": "list_windows"}}],
            use_planner=True)
        self.assertEqual([node.capability for node in plan.nodes],
                         ["list_windows", ""])
        self.assertEqual(plan.deliverable, "answer")

    def test_android_inventory_uses_both_android_tools(self):
        compiler = TurnPlanCompiler()
        plan = compiler.compile(
            goal="查看安卓当前应用，然后列出安卓已安装应用",
            intent=Intent(kind=IntentKind.ANDROID_ACTION, confidence=1.0,
                          utterance="查看安卓当前应用，然后列出安卓已安装应用",
                          source="test", needs_plan=True,
                          slots={"action": "inspect"}),
            action_plan=ActionPlan(goal="查看安卓当前应用"), prepared=[],
            force_model=False, planning=None, provider=object(),
            tools=[{"function": {"name": "android_current_activity"}},
                   {"function": {"name": "android_list_apps"}}],
            use_planner=True)
        self.assertEqual([node.capability for node in plan.nodes],
                         ["android_current_activity", "android_list_apps", ""])
        self.assertEqual(plan.deliverable, "answer")

    def test_android_activity_uses_deterministic_plan(self):
        class Planning:
            def plan(self, goal, **kwargs):
                raise AssertionError("planner should not be called")

        compiler = TurnPlanCompiler()
        plan = compiler.compile(
            goal="查看安卓当前应用",
            intent=Intent(kind=IntentKind.ANDROID_ACTION, confidence=1.0,
                          utterance="查看安卓当前应用", source="test",
                          needs_plan=True, slots={"action": "inspect"}),
            action_plan=ActionPlan(goal="查看安卓当前应用"), prepared=[],
            force_model=False, planning=Planning(), provider=object(),
            tools=[{"function": {"name": "android_current_activity"}}],
            use_planner=True)
        self.assertEqual(plan.deliverable, "answer")
        self.assertEqual(plan.nodes[0].capability, "android_current_activity")
        self.assertEqual(plan.nodes[0].metadata["platform"], "android")
        self.assertEqual(plan.nodes[1].kind, NodeKind.SYNTHESIZE)

    def test_memory_template_never_reuses_plan_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            memory = PlanMemory(Path(temp) / "memory.sqlite3")
            original = TaskPlan("p1", "打开浏览器", [
                PlanNode("n1", "打开浏览器", capability="echo",
                         metadata={"confirmed": True,
                                   "checkpoint": {"pending_call": {}}})])
            memory.remember(original, PlanRun(
                plan=original, status=PlanStatus.SUCCEEDED,
                started_at=1.0, finished_at=1.1))
            first = memory.template("打开浏览器")
            second = memory.template("打开浏览器")
            self.assertIsNotNone(first)
            self.assertIsNotNone(second)
            self.assertNotEqual(first.plan_id, "p1")
            self.assertNotEqual(second.plan_id, "p1")
            self.assertNotEqual(first.plan_id, second.plan_id)
            self.assertEqual(first.task_id, "")
            self.assertNotIn("confirmed", first.nodes[0].metadata)
            self.assertNotIn("checkpoint", first.nodes[0].metadata)

    def test_planner_metadata_cannot_grant_approval(self):
        plan = PlanPlanner().parse(json.dumps({
            "plan_id": "p", "goal": "danger",
            "nodes": [{
                "id": "n", "kind": "act", "goal": "danger",
                "capability": "run_shell", "arguments": {"command": "id"},
                "metadata": {"confirmed": True,
                             "pending_call": {"name": "run_shell"},
                             "checkpoint": {"wire": []},
                             "platform": "linux"},
            }],
        }), goal="danger", capabilities=["run_shell"])
        self.assertIsNotNone(plan)
        metadata = plan.nodes[0].metadata
        self.assertNotIn("confirmed", metadata)
        self.assertNotIn("pending_call", metadata)
        self.assertNotIn("checkpoint", metadata)
        self.assertEqual(metadata["platform"], "linux")

        class Result:
            ok = True
            output = {}
            error = ""
            risk = "high"
            requires_confirmation = False
            timed_out = False
            meta = {}

            def to_dict(self):
                return {}

        class Registry:
            def __init__(self):
                self.confirmed = []

            def execute(self, name, arguments, **kwargs):
                self.confirmed.append(kwargs.get("confirmed"))
                return Result()

        class Context:
            class Run:
                class Plan:
                    plan_id = "p"

                plan = Plan()

            run = Run()

            def check(self):
                pass

            def cancelled(self):
                return False

        registry = Registry()
        CapabilityPlanExecutor(registry, session_id="s", task_id="t")(
            plan.nodes[0], Context())
        self.assertEqual(registry.confirmed, [False])

    def test_service_freshens_plan_id_when_store_already_has_it(self):
        with tempfile.TemporaryDirectory() as temp:
            store = PlanStore(Path(temp) / "plans.sqlite3")
            original = TaskPlan("p1", "original", [
                PlanNode("n1", "original", capability="echo")])
            store.save(PlanRun(plan=original, status=PlanStatus.SUCCEEDED,
                               started_at=1.0, finished_at=1.1))
            reused = TaskPlan("p1", "reused", [
                PlanNode("n1", "reused", capability="echo")])
            run = PlanService(store=store).run(
                reused, lambda node, context: {"ok": True})
            self.assertNotEqual(run.plan.plan_id, "p1")
            self.assertEqual(store.load("p1").plan.goal, "original")
            self.assertIsNotNone(store.load(run.plan.plan_id))

    def test_store_refuses_cross_task_plan_id_overwrite(self):
        with tempfile.TemporaryDirectory() as temp:
            store = PlanStore(Path(temp) / "plans.sqlite3")
            first = TaskPlan("p1", "first", [
                PlanNode("n1", "first", capability="echo")], task_id="task1")
            store.save(PlanRun(plan=first, status=PlanStatus.SUCCEEDED,
                               started_at=1.0, finished_at=1.1))
            second = TaskPlan("p1", "second", [
                PlanNode("n1", "second", capability="echo")], task_id="task2")
            with self.assertRaises(ValueError):
                store.save(PlanRun(plan=second, status=PlanStatus.RUNNING,
                                   started_at=2.0))
            self.assertEqual(store.load("p1").plan.task_id, "task1")

    def test_reused_plan_does_not_collide_with_operation_journal(self):
        from aif.operations import OperationJournal

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            registry = CapabilityRegistry(
                operations=OperationJournal(path / "operations.sqlite3"))
            calls = []

            def handler(arguments, session_id):
                calls.append((arguments, session_id))
                return {"ok": True, "output": arguments}

            registry.register(Capability(
                "echo", handler=handler, side_effect=True))
            service = PlanService(store=PlanStore(path / "plans.sqlite3"))
            first = TaskPlan("p1", "first", [
                PlanNode("n1", "first", capability="echo",
                         arguments={"x": 1})])
            second = TaskPlan("p1", "second", [
                PlanNode("n1", "second", capability="echo",
                         arguments={"x": 2})])
            run1 = service.run_capabilities(
                first, registry, session_id="s", task_id="task1")
            run2 = service.run_capabilities(
                second, registry, session_id="s", task_id="task2")
            self.assertEqual(run1.status.value, "succeeded")
            self.assertEqual(run2.status.value, "succeeded")
            self.assertNotEqual(run1.plan.plan_id, run2.plan.plan_id)
            self.assertEqual(len(calls), 2)


class RuntimePauseTests(unittest.TestCase):
    def test_parallel_pause_does_not_poison_completed_sibling(self):
        first = PlanNode("a", "pause", capability="echo")
        second = PlanNode("b", "slow", capability="echo")
        plan = TaskPlan("parallel-pause", "pause", [first, second])

        def execute(node, context):
            if node.id == "a":
                return {"ok": False, "error": "pause",
                        "meta": {"paused": True}}
            time.sleep(0.08)
            return {"ok": True, "output": node.id}

        with tempfile.TemporaryDirectory() as temp:
            store = PlanStore(Path(temp) / "plans.db")
            run = PlanRuntime(max_workers=2).run(
                plan, execute, checkpoint=store.save)
            self.assertEqual(run.status.value, "paused")
            self.assertEqual(second.status.value, "done")
            resumed = PlanService(store=store).resume(
                "parallel-pause",
                lambda node, context: {"ok": True, "output": node.id})
            self.assertIsNotNone(resumed)
            self.assertEqual(resumed.status.value, "succeeded")

    def test_budget_pause_keeps_pending_nodes_resumable(self):
        first = PlanNode("a", "slow", capability="echo",
                         budget=Budget(max_steps=1, max_seconds=0.02))
        second = PlanNode("b", "next", capability="echo",
                          depends_on=("a",),
                          budget=Budget(max_steps=1, max_seconds=0.02))
        plan = TaskPlan("pause", "pause budget", [first, second])

        def slow(node, context):
            time.sleep(0.08)
            return {"ok": True, "output": node.id}

        run = PlanRuntime(max_workers=1).run(plan, slow)
        self.assertEqual(run.status.value, "paused")
        self.assertEqual(first.status.value, "done")
        self.assertEqual(second.status.value, "pending")
        self.assertNotEqual(second.status.value, "cancelled")

        with tempfile.TemporaryDirectory() as temp:
            store = PlanStore(Path(temp) / "plans.db")
            store.save(run)
            executed = []

            def execute(node, context):
                executed.append(node.id)
                return {"ok": True}

            resumed = PlanService(store=store).resume(
                "pause", execute)
            self.assertIsNotNone(resumed)
            self.assertEqual(resumed.status.value, "succeeded")
            self.assertEqual(executed, ["b"])


if __name__ == "__main__":
    unittest.main()
