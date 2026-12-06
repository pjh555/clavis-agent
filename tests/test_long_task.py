from __future__ import annotations

import json
import tempfile
import unittest

from aif.capability import CapabilityRegistry, PermissionPolicy
from aif.cognitive.base import ModelReply, ProviderCapabilities, ToolCall
from aif.cognitive.engine import CognitiveEngine, TurnRequest
from aif.cognitive.long_task import (
    LongTaskBudget, TaskCheckpoint, TaskChecklist, trim_wire,
)
from aif.cognitive.router import ModelRouter
from aif.device import DeviceFabric
from aif.events import EventStore
from aif.feedback import FeedbackRouter
from aif.memory import ContextGraph
from aif.planning import PlanNode, TaskPlan
from aif.protocol import TaskStatus, TerminalKind


class SequenceProvider:
    name = "sequence"
    style = "chat"

    def __init__(self, tool_calls: int = 3):
        self.calls = 0
        self.tool_calls = tool_calls

    def capabilities(self):
        return ProviderCapabilities(styles=["chat"])

    def complete(self, request):
        self.calls += 1
        if self.calls <= self.tool_calls:
            return ModelReply(
                tool_calls=[ToolCall(
                    id=f"c{self.calls}", name="echo",
                    arguments={"index": self.calls})],
                raw_assistant={
                    "role": "assistant", "content": None,
                    "tool_calls": [{
                        "id": f"c{self.calls}", "type": "function",
                        "function": {"name": "echo",
                                     "arguments": json.dumps(
                                         {"index": self.calls})},
                    }],
                },
                usage={"total_tokens": 2},
            )
        return ModelReply(text="long task done", usage={"total_tokens": 3})


class PlanTests(unittest.TestCase):
    def test_multi_clause_goal_becomes_checklist(self):
        plan = TaskChecklist.from_goal("打开浏览器然后搜索资料并总结")
        self.assertGreaterEqual(len(plan.items), 2)
        self.assertIn("任务计划", plan.render())
        self.assertEqual(plan.as_dict()["goal"], "打开浏览器然后搜索资料并总结")

    def test_single_clause_does_not_render_noise(self):
        plan = TaskChecklist.from_goal("总结当前页面")
        self.assertEqual(len(plan.items), 1)
        self.assertEqual(plan.render(), "")

    def test_budget_disabled_uses_aif_max_steps(self):
        budget = LongTaskBudget.from_config({
            "aif": {"max_steps": 7, "long_task": {"enabled": False}}})
        self.assertEqual(budget.max_steps, 7)
        self.assertEqual(budget.max_tool_calls, 28)

    def test_checkpoint_is_serializable_and_safe_tail(self):
        wire = [
            {"role": "tool", "content": "orphan"},
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
        ]
        trimmed = trim_wire(wire)
        self.assertEqual(trimmed[0]["role"], "user")
        checkpoint = TaskCheckpoint(wire=wire, plan={"goal": "x"},
                                    iterations=2, tool_calls=3)
        restored = TaskCheckpoint.from_dict(checkpoint.as_dict())
        self.assertEqual(restored.iterations, 2)
        self.assertEqual(restored.tool_calls, 3)
        self.assertEqual(restored.wire[0]["role"], "user")


class LongTaskTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = EventStore(self.temp.name + "/aif.db")
        self.device = DeviceFabric(self.store, self.temp.name,
                                   terminal=TerminalKind.DESKTOP)
        self.history = {}

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def make_engine(self, provider, *, max_steps=2, max_tool_calls=2):
        config = {
            "system_prompt": "你是助手", "max_tokens": 64, "temperature": 0.2,
            "computer_control": {"enabled": True},
            "aif": {
                "max_steps": 2,
                "long_task": {
                    "enabled": True,
                    "max_steps": max_steps,
                    "max_tool_calls": max_tool_calls,
                    "max_seconds": 60,
                },
            },
        }
        router = ModelRouter()
        router.add("fake", provider, primary=True)
        registry = CapabilityRegistry(PermissionPolicy(lambda: config), self.store)
        calls = []

        def executor(name, arguments, cfg, sid):
            calls.append((name, arguments))
            return {"ok": True, "output": {"index": arguments.get("index")}}

        engine = CognitiveEngine(
            config_provider=lambda: config,
            router=router,
            registry=registry,
            store=self.store,
            device=self.device,
            memory=ContextGraph(self.store),
            feedback=FeedbackRouter(lambda: config),
            history_load=lambda sid: list(self.history.get(sid, [])),
            history_save=lambda sid, messages: self.history.__setitem__(
                sid, list(messages)),
            specs_provider=lambda cfg, sid: [
                {"type": "function", "function": {
                    "name": "echo", "description": "echo",
                    "parameters": {"type": "object"}}}],
            tool_executor=executor,
            environment_provider=lambda: {},
            prepare_attachments=lambda attachments: [],
            user_content_builder=lambda message, prepared, style: message,
            attachment_history_text=lambda message, prepared: message,
            collect_artifacts=lambda result, seen: [],
            reply_files=lambda text, artifacts: [],
        )
        return engine, calls

    def test_long_task_pauses_and_resumes_from_checkpoint(self):
        provider = SequenceProvider(tool_calls=3)
        engine, calls = self.make_engine(provider, max_steps=2, max_tool_calls=2)
        first = engine.handle_turn(TurnRequest(
            message="先搜索资料然后总结", session_id="s"))
        self.assertEqual(first.task.status, TaskStatus.PAUSED)
        self.assertIn("继续", first.reply)
        self.assertEqual(len(calls), 2)
        checkpoint = first.task.meta.get("cognitive_checkpoint")
        self.assertTrue(checkpoint)
        self.assertEqual(checkpoint["iterations"], 2)
        self.assertEqual(checkpoint["tool_calls"], 2)
        self.assertEqual(len(first.task.meta["task_plan"]["items"]), 2)

        resumed = engine.resume_task(first.task.task_id)
        self.assertEqual(resumed.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(resumed.reply, "long task done")
        self.assertEqual(len(calls), 3)
        self.assertEqual(resumed.task.result["iterations"], 4)
        self.assertFalse(resumed.task.meta.get("cognitive_checkpoint"))

    def test_continue_intent_resumes_paused_task(self):
        provider = SequenceProvider(tool_calls=3)
        engine, calls = self.make_engine(provider, max_steps=2, max_tool_calls=2)
        first = engine.handle_turn(TurnRequest(
            message="先搜索资料然后总结", session_id="s"))
        self.assertEqual(first.task.status, TaskStatus.PAUSED)
        continued = engine.handle_turn(TurnRequest(message="继续", session_id="s"))
        self.assertEqual(continued.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(len(calls), 3)

    def test_default_budget_keeps_short_tasks_working(self):
        provider = SequenceProvider(tool_calls=1)
        engine, calls = self.make_engine(provider, max_steps=12, max_tool_calls=48)
        result = engine.handle_turn(TurnRequest(message="普通任务", session_id="s"))
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
