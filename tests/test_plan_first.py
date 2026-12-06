from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from aif.capability import Capability, CapabilityRegistry, PermissionPolicy
from aif.cognitive.base import ModelReply, ProviderCapabilities
from aif.cognitive.engine import CognitiveEngine, TurnRequest
from aif.cognitive.router import ModelRouter
from aif.device import DeviceFabric
from aif.events import EventStore
from aif.feedback import FeedbackRouter
from aif.memory import ContextGraph
from aif.planning import PlanSearch, PlanPlanner, PlanService, PlanStore
from aif.protocol import TaskStatus, TerminalKind


class PlanJSONProvider:
    name = "plan"
    style = "chat"

    def __init__(self):
        self.calls = 0

    def capabilities(self):
        return ProviderCapabilities(styles=["chat"])

    def complete(self, request):
        self.calls += 1
        return ModelReply(text=json.dumps({
            "plan_id": "p",
            "goal": "打开测试应用",
            "nodes": [{
                "id": "n1", "kind": "act", "goal": "打开测试应用",
                "capability": "echo", "arguments": {"x": 1},
                "resources": ["app:test"],
            }],
        }))


class PlanFirstTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = EventStore(self.temp.name + "/aif.db")
        self.device = DeviceFabric(self.store, self.temp.name,
                                   terminal=TerminalKind.DESKTOP)
        self.history = {}

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def make_engine(self, provider):
        config = {
            "system_prompt": "", "max_tokens": 64, "temperature": 0.2,
            "computer_control": {"enabled": True, "allow_shell": True},
            "aif": {"execution": {"mode": "plan"},
                    "planning": {"samples": 1}},
        }
        router = ModelRouter()
        router.add("fake", provider, primary=True)
        registry = CapabilityRegistry(PermissionPolicy(lambda: config), self.store)
        calls = []

        def executor(name, arguments, cfg, sid):
            calls.append((name, arguments))
            return {"ok": True, "output": {"echo": arguments}}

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
                {"type": "function", "function": {
                    "name": name, "parameters": {"type": "object"}}}
                for name in ("echo", "run_shell", "read_attachment")],
            tool_executor=executor,
            environment_provider=lambda: {},
            prepare_attachments=lambda attachments: [],
            user_content_builder=lambda message, prepared, style: message,
            attachment_history_text=lambda message, prepared: message,
            collect_artifacts=lambda result, seen: [],
            reply_files=lambda text, artifacts: [],
            planning=PlanService(
                store=PlanStore(Path(self.temp.name) / "plans.db"),
                search=PlanSearch(PlanPlanner(), samples=1)),
        )
        registry.register(Capability(
            "echo", handler=lambda args, sid: {"ok": True, "output": args}))
        return engine, calls

    def test_plan_mode_bypasses_react(self):
        provider = PlanJSONProvider()
        engine, calls = self.make_engine(provider)
        result = engine.handle_turn(TurnRequest(
            message="打开测试应用", session_id="s",
            options={"force_model": True}))
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(calls, [("echo", {"x": 1})])
        self.assertEqual(provider.calls, 1)

    def test_plan_mode_pauses_for_high_risk_and_resumes(self):
        class RiskProvider(PlanJSONProvider):
            def complete(self, request):
                self.calls += 1
                return ModelReply(text=json.dumps({
                    "plan_id": "risk",
                    "goal": "执行命令",
                    "nodes": [{
                        "id": "n1", "kind": "act", "goal": "执行命令",
                        "capability": "run_shell",
                        "arguments": {"command": "echo hi"},
                    }],
                }))

        provider = RiskProvider()
        engine, calls = self.make_engine(provider)
        engine.registry.register(Capability(
            "run_shell", risk=__import__("aif.protocol", fromlist=["RiskLevel"]).RiskLevel.HIGH,
            handler=lambda args, sid: {"ok": True, "output": "hi"}))
        first = engine.handle_turn(TurnRequest(
            message="打开测试应用", session_id="s",
            options={"force_model": True}))
        self.assertEqual(first.task.status, TaskStatus.WAITING_CONFIRMATION)
        self.assertEqual(calls, [])
        approval_id = first.task.meta["approval"]["id"]
        resumed = engine.resume_task(first.task.task_id, approval_id=approval_id)
        self.assertEqual(resumed.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(calls, [("run_shell", {"command": "echo hi"})])

    def test_plan_mode_records_task_plan(self):
        provider = PlanJSONProvider()
        engine, calls = self.make_engine(provider)
        result = engine.handle_turn(TurnRequest(
            message="打开测试应用", session_id="s",
            options={"force_model": True}))
        self.assertNotEqual(result.task.meta["task_plan"]["plan_id"], "p")
        self.assertEqual(result.task.meta["execution_mode"], "plan")

    def test_research_plan_delivers_checked_answer_from_saved_tool_output(self):
        class ResearchProvider(PlanJSONProvider):
            def complete(self, request):
                self.calls += 1
                if request.options["surface"] == "task-planner":
                    return ModelReply(text=json.dumps({"nodes": [{
                        "id": "source", "goal": "read the invoice",
                        "capability": "read_attachment", "arguments": {"id": "invoice"}}]}))
                self.answer_request = request
                evidence = json.loads(request.messages[0]["content"])["evidence"]
                value = next(item["value"] for item in evidence[0]["fields"]
                             if item["path"] == "/output/subtotal")
                return ModelReply(text=json.dumps({
                    "claims": [{"kind": "number", "source": self.source_id,
                                "path": "/output/subtotal", "value": value}],
                    "unresolved": self.unresolved}))

        for evidence_id, unfinished, expected in (
                ("source", [], "coverage_unverified"), ("invented", [], "unsupported_claims"),
                ("source", ["未找到税额"], "partial_answer")):
            with self.subTest(expected=expected):
                provider = ResearchProvider()
                provider.source_id, provider.unresolved = evidence_id, unfinished
                engine, _ = self.make_engine(provider)
                reads = []

                def read(name, arguments, config, session_id):
                    reads.append((name, arguments))
                    return {"ok": True, "output": {"subtotal": 21}}

                engine.tool_executor = read
                turn = engine.handle_turn(TurnRequest(
                    message="打开测试应用并给出发票结论", session_id=expected,
                    options={"force_model": True, "server_tools": ["deepseek_web_search"]}))
                self.assertEqual(turn.task.result["completion"]["code"], expected)
                self.assertEqual(turn.task.status, TaskStatus.FAILED)
                self.assertEqual(reads, [("read_attachment", {"id": "invoice"})])
                self.assertEqual(provider.answer_request.tools, [])
                self.assertEqual(provider.answer_request.options["server_tools"], [])
                self.assertEqual(provider.calls, 2)
                if expected == "coverage_unverified":
                    self.assertIn("数值：21", turn.reply)
                    self.assertIn("尚未逐项核验", turn.reply)
                    self.assertEqual(turn.task.result["completion"]["evidence_ids"], ["source"])
                elif expected == "partial_answer":
                    self.assertIn("未找到税额", turn.reply)
                else:
                    self.assertNotIn("数值：21", turn.reply)

    def test_live_answer_checks_reject_wrong_facts_even_with_a_real_source(self):
        amount_a = {"source": "invoice", "path": "/output/a"}
        amount_b = {"source": "invoice", "path": "/output/b"}

        class Provider(PlanJSONProvider):
            def complete(self, request):
                if request.options["surface"] == "task-planner":
                    return ModelReply(text=json.dumps({"deliverable": "answer", "nodes": [{
                        "id": "invoice", "goal": "read", "capability": "read_attachment"}]}))
                self.payload = json.loads(request.messages[0]["content"])
                return ModelReply(text=json.dumps(self.result))

        cases = (
            ("sum_exact", [{"kind": "sum", "terms": [amount_a, amount_b], "value": "0.3"}],
             "", "coverage_unverified", "合计：0.3"),
            ("sum_wrong", [{"kind": "sum", "terms": [amount_a, amount_b], "value": "0.4"}],
             "", "unsupported_claims", ""),
            ("quote_wrong", [{"kind": "quote", "source": "invoice",
                              "path": "/output/note", "quote": "Approved"}],
             "", "unsupported_claims", ""),
            ("quote_precise", [{"kind": "quote", "source": "invoice",
                                "path": "/output/note", "quote": "pending review"}],
             "", "coverage_unverified", "原文摘录：pending review"),
            ("not_in_view", [{"kind": "number", "source": "invoice",
                              "path": "/output/hidden/0/actual", "value": "999"}],
             "", "unsupported_claims", ""),
            ("draft_only", [], "原文没有足够信息下结论。", "unverified_answer", "未核验的草稿"),
        )
        for name, claims, draft, code, expected_text in cases:
            with self.subTest(name=name):
                provider = Provider()
                provider.result = {"claims": claims, "draft": draft, "unresolved": []}
                engine, _ = self.make_engine(provider)
                receipt = {"a": 0.1, "b": 0.2, "note": "Status: pending review"}
                receipt.update({f"padding{i}": i for i in range(32)})
                receipt["hidden"] = [{"actual": 999}]
                engine.tool_executor = lambda *_: {"ok": True, "output": receipt}
                turn = engine.handle_turn(TurnRequest(
                    message="打开测试应用并给出资料结论", session_id=name,
                    options={"force_model": True}))
                completion = turn.task.result["completion"]
                self.assertEqual(completion["code"], code)
                self.assertEqual(turn.task.status, TaskStatus.FAILED)
                visible = {field["path"] for source in provider.payload["evidence"]
                           for field in source["fields"]}
                self.assertNotIn("/output/hidden/0/actual", visible)
                if expected_text:
                    self.assertIn(expected_text, turn.reply)
                if code == "unsupported_claims":
                    self.assertNotIn("Approved", turn.reply)
                    self.assertNotIn("0.4", turn.reply)
                    self.assertNotIn("999", turn.reply)

    def test_request_contract_binds_fields_and_completes_each_requirement_without_a_model(self):
        def ref(source, field):
            return {"source": source, "path": "/output/" + field}

        provider = PlanJSONProvider()
        engine, _ = self.make_engine(provider)
        sources = {
            "a": {"capability": "read_attachment", "arguments": {"path": "/fixture/a.json"},
                  "format": "json"},
            "b": {"capability": "read_attachment", "arguments": {"path": "/fixture/b.json"},
                  "format": "json"},
        }
        requirements = [
            {"id": "subtotal", "label": "小计", "kind": "number",
             "inputs": [ref("a", "subtotal")]},
            {"id": "tax", "label": "税额", "kind": "number", "inputs": [ref("b", "tax")]},
            {"id": "total", "label": "合计", "kind": "sum",
             "inputs": [ref("a", "subtotal"), ref("b", "tax")],
             "checks": [{**ref("a", "currency"), "equals": "CNY"},
                        {**ref("b", "currency"), "equals": "CNY"}]},
        ]
        for mode, expected in (
                ("complete", ["met", "met", "met"]),
                ("wrong_currency", ["met", "met", "unmet"]),
                ("wrong_field", ["met", "unmet", "unmet"]),
                ("unavailable", ["met", "unmet", "unmet"]),
                ("duplicate_json_key", ["met", "unmet", "unmet"])):
            with self.subTest(mode=mode):
                seen = []

                def read(name, args, config, session):
                    seen.append((name, args["path"]))
                    if args["path"].endswith("/a.json"):
                        text = '{"subtotal": 0.1, "tax": 700, "currency": "CNY"}'
                    else:
                        if mode == "unavailable":
                            return {"ok": False, "error": "file unavailable"}
                        text = {
                            "wrong_field": '{"fee": 0.2, "currency": "CNY"}',
                            "wrong_currency": '{"tax": 0.2, "currency": "USD"}',
                            "duplicate_json_key": '{"tax": 0.2, "tax": 999, "currency": "CNY"}',
                        }.get(mode, '{"subtotal": 800, "tax": 0.2, "currency": "CNY"}')
                    return {"ok": True, "output": {"text": text, "truncated": False}}

                engine.tool_executor = read
                result = engine.handle_turn(TurnRequest(
                    message="给出小计、税额和合计", session_id=mode,
                    options={"answer_contract": {"sources": sources,
                                                 "requirements": requirements}}))
                report = result.task.result["completion"]
                self.assertEqual([item["status"] for item in report["requirements"]], expected)
                self.assertEqual(report["code"], "contract_satisfied" if mode == "complete"
                                 else "contract_partial")
                self.assertEqual(result.task.status, TaskStatus.SUCCEEDED if mode == "complete"
                                 else TaskStatus.FAILED)
                self.assertEqual(sorted(seen), [("read_attachment", "/fixture/a.json"),
                                                ("read_attachment", "/fixture/b.json")])
                self.assertEqual(provider.calls, 0)
                if mode == "complete":
                    self.assertEqual(result.reply, "小计：0.1\n税额：0.2\n合计：0.3")
                else:
                    self.assertNotIn("合计：0.3", result.reply)

    def test_invalid_contract_does_not_fall_back_to_tools_or_model(self):
        provider = PlanJSONProvider()
        engine, calls = self.make_engine(provider)
        result = engine.handle_turn(TurnRequest(
            message="给出合计", session_id="invalid",
            options={"answer_contract": {
                "sources": {"bad": {"capability": "run_shell", "arguments": {"command": "true"}}},
                "requirements": []}}))
        self.assertEqual(result.task.result["completion"]["code"], "invalid_contract")
        self.assertEqual(calls, [])
        self.assertEqual(provider.calls, 0)

    def test_chat_review_shows_fields_and_executes_only_after_bound_confirmation(self):
        class ProposalProvider(PlanJSONProvider):
            def complete(self, request):
                self.calls += 1
                self.request = request
                return ModelReply(text=json.dumps({
                    "requirements": [{
                        "id": "subtotal", "label": "小计", "kind": "number",
                        "inputs": [{"source": "S1", "path": "/output/subtotal"}],
                    }],
                    "needs_clarification": "",
                }))

        provider = ProposalProvider()
        engine, calls = self.make_engine(provider)
        registered = []

        def no_full_preparation(items):
            if items:
                self.fail("review cannot prepare attachment contents")
            return []

        def read(name, args, *_):
            calls.append((name, args))
            return {"ok": True, "output": {"text": '{"subtotal": 42, "tax": 100}',
                                            "truncated": False}}

        engine.prepare_attachments = no_full_preparation
        engine.review_attachment_metadata = lambda items: [{"path": item["path"]} for item in items]
        engine.tool_executor = read
        engine.register_attachments = lambda sid, items: registered.extend(
            (sid, item["path"]) for item in items)
        proposal = engine.handle_turn(TurnRequest(
            message="严格验收：给出发票的小计", session_id="s",
            attachments=[{"path": "/fixture/invoice.json"}]))
        self.assertEqual(proposal.task_status, "waiting_contract_review")
        self.assertIn("/output/subtotal", proposal.reply)
        self.assertIn("/fixture/invoice.json", proposal.reply)
        self.assertEqual(provider.request.tools, [])
        self.assertEqual(provider.request.options["server_tools"], [])
        self.assertNotIn("/fixture/", provider.request.messages[0]["content"])
        self.assertEqual(registered, [])
        self.assertEqual(calls, [])

        command = "确认验收 " + proposal.task.task_id
        engine.handle_turn(TurnRequest(command, session_id="another"))
        engine.handle_turn(TurnRequest("确认", session_id="s"))
        self.assertIn("任务编号", engine.handle_turn(
            TurnRequest("确认验收", session_id="s")).reply)
        engine.resume_task(proposal.task.task_id)
        self.assertEqual(registered, [])
        self.assertEqual(calls, [])

        result = engine.handle_turn(TurnRequest(command, session_id="s",
                                               attachments=[{"path": "/not-authorized.json"}]))
        self.assertEqual(result.reply, "小计：42")
        self.assertEqual(result.task.result["completion"]["code"], "contract_satisfied")
        self.assertEqual(registered, [("s", "/fixture/invoice.json")])
        self.assertEqual(calls, [("read_attachment", {"path": "/fixture/invoice.json"})])
        self.assertEqual(provider.calls, 1)
        engine.handle_turn(TurnRequest(command, session_id="s"))
        self.assertEqual(len(calls), 1)

    def test_chat_review_rejects_invented_sources_and_can_cancel_valid_draft(self):
        class ProposalProvider(PlanJSONProvider):
            source = "S2"

            def complete(self, request):
                return ModelReply(text=json.dumps({
                    "requirements": [{"id": "text", "kind": "quote", "inputs": [
                        {"source": self.source, "path": "/output/text"}]}],
                    "needs_clarification": "",
                }))

        provider = ProposalProvider()
        engine, calls = self.make_engine(provider)
        engine.review_attachment_metadata = lambda _: [{"path": "/fixture/note.txt"}]
        request = TurnRequest("严格验收：摘录文本", session_id="s",
                              attachments=[{"path": "/fixture/note.txt"}])
        invalid = engine.handle_turn(request)
        self.assertIsNone(invalid.task)
        self.assertIn("未提供的来源", invalid.reply)
        provider.source = "S1"
        valid = engine.handle_turn(request)
        command = "取消验收 " + valid.task.task_id
        cancelled = engine.handle_turn(TurnRequest(command, session_id="s"))
        self.assertEqual(cancelled.task.status, TaskStatus.CANCELLED)
        engine.handle_turn(TurnRequest("确认验收 " + valid.task.task_id, session_id="s"))
        self.assertEqual(calls, [])

        expiring = engine.handle_turn(request)
        self.store.update_task(expiring.task.task_id, meta={
            "contract_review": {**expiring.task.meta["contract_review"], "expires_at": 0}})
        expired = engine.handle_turn(TurnRequest("确认验收 " + expiring.task.task_id, session_id="s"))
        self.assertIn("过期", expired.reply)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
