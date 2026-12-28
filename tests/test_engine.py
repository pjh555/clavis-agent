import json
import tempfile
import threading
import unittest

from aif.capability import CapabilityRegistry, PermissionPolicy
from aif.cognitive.base import ModelReply, ProviderCapabilities, ProviderError, ToolCall
from aif.cognitive.engine import CognitiveEngine, TurnRequest
from aif.cognitive.router import ModelRouter
from aif.device import DeviceFabric
from aif.events import EventStore
from aif.feedback import FeedbackRouter
from aif.memory import ContextGraph
from aif.protocol import Modality, TaskStatus, TerminalKind


class FakeProvider:
    name = "fake"
    style = "chat"

    def __init__(self, tool_name="echo", arguments=None):
        self.calls = 0
        self.requests = []
        self.tool_name = tool_name
        self.arguments = arguments if arguments is not None else {"x": 1}

    def capabilities(self):
        return ProviderCapabilities(styles=["chat"])

    def complete(self, request):
        self.requests.append(request)
        self.calls += 1
        if self.calls == 1:
            return ModelReply(
                tool_calls=[ToolCall(id="c1", name=self.tool_name,
                                     arguments=self.arguments)],
                raw_assistant={"role": "assistant", "content": None,
                               "tool_calls": [{"id": "c1", "type": "function",
                                               "function": {"name": self.tool_name,
                                                            "arguments": json.dumps(self.arguments)}}]},
                usage={"total_tokens": 2},
            )
        return ModelReply(text="done", usage={"total_tokens": 3})


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = EventStore(self.temp.name + "/aif.db")
        self.device = DeviceFabric(self.store, self.temp.name, terminal=TerminalKind.DESKTOP)
        self.history = {}

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def make_engine(self, config=None, provider=None):
        config = config or {
            "system_prompt": "你是助手", "max_tokens": 64, "temperature": 0.2,
            "computer_control": {"enabled": True, "allow_audio": True},
        }
        self.provider = provider or FakeProvider()
        router = ModelRouter()
        router.add("fake", self.provider, primary=True)
        registry = CapabilityRegistry(PermissionPolicy(lambda: config), self.store)
        calls = []

        def executor(name, arguments, cfg, sid):
            calls.append((name, arguments))
            return {"ok": True, "output": {"name": name, **arguments}}

        engine = CognitiveEngine(
            config_provider=lambda: config,
            router=router,
            registry=registry,
            store=self.store,
            device=self.device,
            memory=ContextGraph(self.store),
            feedback=FeedbackRouter(lambda: config),
            history_load=lambda sid: list(self.history.get(sid, [])),
            history_save=lambda sid, messages: self.history.__setitem__(sid, list(messages)),
            specs_provider=lambda cfg, sid: [
                {"type": "function", "function": {"name": "echo", "description": "d",
                                                  "parameters": {}}},
                {"type": "function", "function": {"name": "set_audio_volume",
                                                  "description": "d", "parameters": {}}},
                {"type": "function", "function": {"name": "run_shell",
                                                  "description": "d", "parameters": {}}},
                {"type": "function", "function": {"name": "read_url",
                                                  "description": "d", "parameters": {}}},
                {"type": "function", "function": {"name": "set_clipboard",
                                                  "description": "d", "parameters": {}}},
            ],
            tool_executor=executor,
            environment_provider=lambda: {"prompt": "env"},
            prepare_attachments=lambda attachments: [],
            user_content_builder=lambda message, prepared, style: message,
            attachment_history_text=lambda message, prepared: message,
            collect_artifacts=lambda result, seen: [],
            reply_files=lambda text, artifacts: [],
        )
        return engine, calls

    def test_approval_resume_keeps_catalog_and_depth_after_restart(self):
        config = {"computer_control": {"enabled": True, "allow_shell": True}}
        engine, initial_calls = self.make_engine(config, FakeProvider("run_shell", {"command": "true"}))
        turn = engine.handle_turn(TurnRequest(
            message="请处理资料", session_id="s",
            options={"tool_allowlist": {"run_shell", "delegate_subagents", "tool_search"},
                     "tool_denylist": ["tool_search"], "max_agent_depth": 0,
                     "stream_callback": lambda event: None}))
        self.assertEqual(turn.task.status, TaskStatus.WAITING_CONFIRMATION)
        self.assertFalse(initial_calls)
        self.assertNotIn("stream_callback", self.store.get_task(turn.task.task_id)["meta"])

        class Followup(FakeProvider):
            def complete(self, request):
                self.requests.append(request)
                if len(self.requests) == 1:
                    return ModelReply(tool_calls=[
                        ToolCall("new", "echo", {}), ToolCall("child", "delegate_subagents", {})])
                return ModelReply(text="done")

        provider = Followup()
        fresh, calls = self.make_engine(config, provider)
        specs = fresh.specs_provider
        fresh.specs_provider = lambda cfg, sid: specs(cfg, sid) + [
            {"type": "function", "function": {"name": "delegate_subagents", "parameters": {}}}]
        fresh.resume_task(turn.task.task_id, approval_id=turn.task.meta["approval"]["id"])
        self.assertEqual(calls, [("run_shell", {"command": "true"})])
        self.assertEqual({item["function"]["name"] for item in provider.requests[0].tools},
                         {"run_shell", "delegate_subagents"})
        receipts = {item["tool_call_id"]: json.loads(item["content"])
                    for item in provider.requests[1].messages if item.get("role") == "tool"}
        self.assertEqual(receipts["child"]["status"], "depth_exceeded")
        self.assertEqual(receipts["new"]["status"], "not_executed")

    def test_streamed_tools_use_the_same_lifecycle_for_plans_and_model_calls(self):
        from aif.platform_tools import emit_tool_output

        engine, _ = self.make_engine()

        def execute(name, arguments, cfg, sid):
            emit_tool_output("progress")
            return {"ok": True, "output": {"name": name}}

        engine.tool_executor = execute
        for message, key in (("把音量调到 30%", "node_id"), ("你好", "id")):
            with self.subTest(message=message):
                events = []
                engine.handle_turn(TurnRequest(message=message, session_id=key,
                                               options={"stream_callback": events.append}))
                self.assertEqual([item["type"] for item in events],
                                 ["tool_start", "tool_output", "tool_result"])
                self.assertTrue(events[0][key])
                self.assertEqual({item[key] for item in events}, {events[0][key]})
                self.assertEqual(events[1]["text"], "progress")

    def test_image_rejection_retries_only_with_text(self):
        class TextOnly(FakeProvider):
            def complete(self, request):
                self.requests.append(request)
                if "image_url" in str(request.messages):
                    raise ProviderError("image input unsupported", status=415)
                return ModelReply(text="text only")

        for streaming in (False, True):
            with self.subTest(streaming=streaming):
                provider = TextOnly()
                engine, _ = self.make_engine(provider=provider)
                engine.user_content_builder = lambda message, *_: [
                    {"type": "text", "text": message}, {"type": "image_url", "image_url": "sample"}]
                result = engine.handle_turn(TurnRequest(
                    message="分析附件", session_id=str(streaming),
                    options={"stream_callback": lambda event: None} if streaming else {}))
                self.assertEqual(result.reply, "text only")
                self.assertEqual(len(provider.requests), 2)
                self.assertIn("image_url", str(provider.requests[0].messages))
                self.assertNotIn("image_url", str(provider.requests[1].messages))
                self.assertIn("分析附件", str(provider.requests[1].messages))

    def test_cancellation_before_first_output_blocks_provider_fallback(self):
        class Interrupted(FakeProvider):
            def abort(self, request):
                self.calls += 1
                request.options["cancellation"].set()
                raise ProviderError("cancelled", retryable=True)

            complete = stream = abort

        for streaming in (False, True):
            with self.subTest(streaming=streaming):
                primary, backup = Interrupted(), FakeProvider()
                engine, calls = self.make_engine(provider=primary)
                engine.router.add("backup", backup)
                options = {"cancellation": threading.Event(), "realtime": True}
                if streaming:
                    options["stream_callback"] = lambda event: None
                result = engine.handle_turn(TurnRequest(
                    message="你好", session_id=str(streaming), options=options))
                self.assertEqual(result.task.status, TaskStatus.CANCELLED)
                self.assertEqual(primary.calls, 1)
                self.assertEqual(backup.calls, 0)
                self.assertEqual(engine.router.health()["fake"]["failures"], 0)
                self.assertFalse(calls)

    def test_stream_error_after_partial_delivery_never_retries(self):
        class Interrupted(FakeProvider):
            def stream(self, request):
                self.requests.append(request)
                yield {"type": "delta", "text": "partial"}
                raise ProviderError("interrupted", status=400)

        provider = Interrupted()
        engine, calls = self.make_engine(provider=provider)
        engine.user_content_builder = lambda *_: [{"type": "image_url", "image_url": "sample"}]
        result = engine.handle_turn(TurnRequest(
            message="分析附件", session_id="s", options={"stream_callback": lambda event: None}))
        self.assertEqual(result.task.status, TaskStatus.FAILED)
        self.assertEqual(len(provider.requests), 1)
        self.assertFalse(calls)

    def test_cognitive_loop_executes_tools(self):
        engine, calls = self.make_engine()
        result = engine.handle_turn(TurnRequest(message="你好", session_id="s"))
        self.assertEqual(result.reply, "done")
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(len(result.trace), 1)
        self.assertEqual(calls, [("echo", {"x": 1})])
        self.assertEqual(len(self.history["s"]), 2)
        self.assertEqual(self.history["s"][1]["content"], "done")

    def test_direct_plan_skips_model(self):
        engine, calls = self.make_engine()
        result = engine.handle_turn(TurnRequest(message="把音量调到 30%", session_id="s"))
        self.assertEqual(self.provider.calls, 0)
        self.assertTrue(result.plan.direct)
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        self.assertIn("已完成", result.reply)
        self.assertEqual(calls[0][0], "set_audio_volume")

    def test_discussion_turn_cannot_run_direct_or_model_proposed_tools(self):
        engine, calls = self.make_engine()
        result = engine.handle_turn(TurnRequest(
            message="把音量调到 30%", session_id="s",
            options={"discussion_only": True, "server_tools": ["deepseek_web_search"]}))
        self.assertEqual(calls, [])
        self.assertEqual(self.provider.requests[0].tools, [])
        self.assertEqual(self.provider.requests[0].options["server_tools"], [])
        self.assertEqual(result.task.result["completion"]["code"], "discussion_tools_disabled")

    def test_permission_denied_fails_task(self):
        config = {
            "system_prompt": "", "max_tokens": 64,
            "computer_control": {"enabled": True, "allow_audio": False},
        }
        engine, calls = self.make_engine(config)
        result = engine.handle_turn(TurnRequest(message="把音量调到 30%", session_id="s"))
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(result.task.status, TaskStatus.FAILED)
        self.assertIn("未完成", result.reply)
        self.assertEqual(calls, [])

    def test_attachments_force_cognitive(self):
        engine, calls = self.make_engine()
        engine.prepare_attachments = lambda attachments: [{"kind": "text", "name": "a"}]
        result = engine.handle_turn(TurnRequest(message="把音量调到 30%", session_id="s",
                                                attachments=[{"path": "/tmp/a"}]))
        self.assertEqual(self.provider.calls, 2)
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)

    def test_untrusted_content_forces_side_effect_approval(self):
        class TaintProvider:
            name = "fake"
            style = "chat"
            def __init__(self):
                self.calls = 0
            def capabilities(self):
                return ProviderCapabilities(styles=["chat"])
            def complete(self, request):
                self.calls += 1
                if self.calls == 1:
                    return ModelReply(tool_calls=[ToolCall(
                        "r1", "read_url", {"url": "https://example.com"})])
                if self.calls == 2:
                    return ModelReply(tool_calls=[ToolCall(
                        "w1", "set_clipboard", {"text": "from page"})])
                return ModelReply(text="done")

        engine, calls = self.make_engine(provider=TaintProvider())
        result = engine.handle_turn(TurnRequest(message="检查 https://example.com 页面", session_id="s"))
        self.assertEqual(result.task.status, TaskStatus.WAITING_CONFIRMATION)
        self.assertEqual([name for name, _ in calls], ["read_url"])
        self.assertEqual(result.task.meta["approval"]["binding"]["capability"],
                         "set_clipboard")
        self.assertIn("taint_sources", result.task.meta)

    def test_model_tool_confirmation_and_resume(self):
        config = {
            "system_prompt": "", "max_tokens": 64,
            "computer_control": {"enabled": True, "allow_shell": True},
        }
        provider = FakeProvider("run_shell", {"command": "echo hi"})
        engine, calls = self.make_engine(config, provider)
        result = engine.handle_turn(TurnRequest(message="请执行一个高风险操作", session_id="s"))
        self.assertEqual(result.task.status, TaskStatus.WAITING_CONFIRMATION)
        self.assertIn("确认", result.reply)
        self.assertEqual(calls, [])
        confirmed = engine.handle_turn(TurnRequest(message="确认", session_id="s"))
        self.assertEqual(confirmed.task.status, TaskStatus.SUCCEEDED)
        self.assertIn("run_shell", confirmed.reply)
        self.assertEqual(calls, [("run_shell", {"command": "echo hi"})])

    def test_subagent_approval_escalates_to_parent_task(self):
        pending = [{
            "name": "researcher", "session_id": "s:sub:researcher:1",
            "child_task_id": "child-task-1",
            "approval": {"id": "approval-child-1"},
        }]
        config = {"computer_control": {"enabled": True}}
        provider = FakeProvider("delegate_subagents", {"goal": "研究"})
        engine, calls = self.make_engine(config, provider)
        engine.specs_provider = lambda cfg, sid: [{
            "type": "function", "function": {
                "name": "delegate_subagents", "description": "delegate",
                "parameters": {"type": "object", "properties": {}}}}]
        engine.tool_executor = lambda name, arguments, cfg, sid: {
            "ok": False, "error": "子代理有步骤需要用户确认",
            "output": {"results": [], "pending_approvals": pending},
        }
        turn = engine.handle_turn(
            TurnRequest(message="委派研究", session_id="s"))
        self.assertEqual(turn.task.status, TaskStatus.WAITING_CONFIRMATION)
        self.assertIn("子代理", turn.reply)
        self.assertEqual(turn.task.meta["escalated_approvals"], pending)
        self.assertIn("confirm", str(turn.feedback.to_dict()))

    def test_resuming_escalated_approval_resumes_child_and_replays_result(self):
        pending = [{
            "name": "researcher", "session_id": "s:sub:researcher:1",
            "child_task_id": "child-task-1",
            "approval": {"id": "approval-child-1"},
        }]
        config = {"computer_control": {"enabled": True}}
        provider = FakeProvider("delegate_subagents", {"goal": "研究"})
        engine, _ = self.make_engine(config, provider)
        engine.specs_provider = lambda cfg, sid: [{
            "type": "function", "function": {
                "name": "delegate_subagents", "description": "delegate",
                "parameters": {"type": "object", "properties": {}}}}]
        engine.tool_executor = lambda name, arguments, cfg, sid: {
            "ok": False, "error": "子代理有步骤需要用户确认",
            "output": {"results": [{
                "name": "researcher", "child_task_id": "child-task-1",
                "ok": False, "status": "waiting_confirmation", "reply": "",
            }], "pending_approvals": pending},
        }
        turn = engine.handle_turn(
            TurnRequest(message="委派研究", session_id="s"))
        original_resume = engine.resume_task
        child_calls = []

        def fake_child_resume(task_id, **kwargs):
            child_calls.append((task_id, kwargs.get("approval_id")))
            from aif.cognitive.engine import TurnResult
            return TurnResult(reply="child done", session_id="s",
                              task_status="succeeded")

        engine.resume_task = fake_child_resume
        resumed = original_resume(
            turn.task.task_id, approval_id=turn.task.meta["approval"]["id"])
        self.assertEqual(child_calls, [("child-task-1", "approval-child-1")])
        self.assertEqual(resumed.task.status, TaskStatus.SUCCEEDED)

    def test_memory_is_added_to_system_prompt(self):
        engine, calls = self.make_engine()
        engine.memory.remember_turn("s", "请记住：我喜欢深色主题。")
        engine.handle_turn(TurnRequest(message="深色主题怎么样", session_id="s"))
        system = self.provider.requests[0].system
        self.assertIn("深色主题", system)

    def test_model_confirmation_can_resume_from_a_fresh_engine(self):
        config = {"computer_control": {"enabled": True, "allow_shell": True}}
        engine, calls = self.make_engine(config, FakeProvider("run_shell", {"command": "true"}))
        turn = engine.handle_turn(TurnRequest(message="执行高风险操作", session_id="s",
                                              options={"confirmed": True}))
        self.assertEqual(turn.task.status, TaskStatus.WAITING_CONFIRMATION)
        self.assertEqual(calls, [])
        class ResumedProvider(FakeProvider):
            def complete(self, request):
                self.requests.append(request)
                return ModelReply(text="resumed from the original receipt")

        provider = ResumedProvider()
        restarted, resumed_calls = self.make_engine(config, provider)
        task_id = turn.task.task_id
        token = turn.task.meta["approval"]["id"]
        self.assertEqual(restarted.resume_task(task_id).task.status, TaskStatus.WAITING_CONFIRMATION)
        self.assertEqual(restarted.resume_task(task_id, approval_id=token).task.status,
                         TaskStatus.SUCCEEDED)
        self.assertEqual(restarted.resume_task(task_id).task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(resumed_calls, [("run_shell", {"command": "true"})])
        self.assertTrue(any(m.get("tool_call_id") == "c1" for m in provider.requests[0].messages))

    def test_approval_resumes_reasoning_without_admitting_remaining_batch(self):
        class Batch(FakeProvider):
            def complete(self, request):
                self.requests.append(request)
                self.calls += 1
                if self.calls == 1:
                    return ModelReply(tool_calls=[
                        ToolCall("approve-one", "run_shell", {"command": "true"}),
                        ToolCall("not-approved", "echo", {"x": "original proposal"}),
                    ])
                if self.calls == 2:
                    return ModelReply(tool_calls=[ToolCall("next", "echo", {"x": "replanned"})])
                return ModelReply(text="summary based on tool results")

        provider = Batch()
        engine, calls = self.make_engine(
            {"computer_control": {"enabled": True, "allow_shell": True}}, provider)
        turn = engine.handle_turn(TurnRequest(message="先处理再总结", session_id="s"))
        self.assertEqual(turn.task.status, TaskStatus.WAITING_CONFIRMATION)
        self.assertEqual(calls, [])
        resumed = engine.resume_task(turn.task.task_id, approval_id=turn.task.meta["approval"]["id"])
        self.assertEqual(resumed.task.status, TaskStatus.SUCCEEDED)
        self.assertIn("summary based on tool results", resumed.reply)
        self.assertEqual(calls, [("run_shell", {"command": "true"}),
                                 ("echo", {"x": "replanned"})])
        receipts = {item["tool_call_id"]: json.loads(item["content"])
                    for item in provider.requests[1].messages if item.get("role") == "tool"}
        self.assertTrue(receipts["approve-one"]["ok"])
        self.assertEqual(receipts["not-approved"]["status"], "not_executed")
        self.assertEqual(resumed.task.result["completion"]["tool_successes"], 2)

    def test_model_completion_cannot_hide_all_failed_tools(self):
        engine, _ = self.make_engine()
        engine.tool_executor = lambda *_: {"ok": False, "error": "source unavailable"}
        result = engine.handle_turn(TurnRequest(message="请处理资料", session_id="s"))
        self.assertEqual(result.task.status, TaskStatus.FAILED)
        self.assertNotEqual(result.reply, "done")
        self.assertEqual(result.task.result["completion"]["code"], "unresolved_tools")
        self.assertEqual(result.task.result["completion"]["unresolved"],
                         [{"tool": "echo", "error": "source unavailable"}])

    def test_alternating_same_calls_stop_without_replaying_successful_effect(self):
        class Repeating(FakeProvider):
            def complete(self, request):
                self.calls += 1
                if self.calls % 2:
                    call = ToolCall(f"c{self.calls}", "set_audio_volume", {"volume": 30})
                else:
                    call = ToolCall(f"c{self.calls}", "echo", {"x": 1})
                return ModelReply(tool_calls=[call])

        engine, calls = self.make_engine(provider=Repeating())
        result = engine.handle_turn(TurnRequest(message="请帮忙处理", session_id="s"))
        self.assertEqual(result.task.result["completion"]["code"], "no_progress")
        self.assertEqual(calls, [("set_audio_volume", {"volume": 30}),
                                 ("echo", {"x": 1}), ("echo", {"x": 1})])

    def test_force_model_does_not_fall_back_to_direct_action(self):
        class Final(FakeProvider):
            def complete(self, request):
                return ModelReply(text="只返回模型的分析")

        engine, calls = self.make_engine(provider=Final())
        turn = engine.handle_turn(TurnRequest(
            message="把音量调到 30%", session_id="s", options={"force_model": True}))
        self.assertEqual(turn.reply, "只返回模型的分析")
        self.assertEqual(calls, [])

    def test_malformed_tool_arguments_do_not_dispatch(self):
        class Broken(FakeProvider):
            def complete(self, request):
                self.calls += 1
                if self.calls == 1:
                    return ModelReply(tool_calls=[ToolCall("bad", "echo", {}, raw_arguments="{")])
                return ModelReply(text="done")

        engine, calls = self.make_engine(provider=Broken())
        turn = engine.handle_turn(TurnRequest(message="处理资料", session_id="s"))
        self.assertEqual(calls, [])
        self.assertEqual(turn.task.result["completion"]["code"], "unresolved_tools")



if __name__ == "__main__":
    unittest.main()
