from __future__ import annotations

import tempfile
import time
import unittest
import threading
from pathlib import Path

from aif.terminal import Application


class FakeConfig:
    def get(self):
        return {"companion": {"cooldown": 1200}}


class FakeModel:
    def complete(self, prompt, *, max_tokens, temperature, surface):
        return None


class FakeTools:
    def execute(self, name, arguments, *, operation_id=""):
        return {"ok": True, "output": []}


class FakePerception:
    def focused_window(self):
        return {"app_id": "qqmusic", "title": "QQ音乐", "pid": 0}

    def a11y(self, *, limit=2000):
        return {"ok": True, "nodes": [{"name": "播放"}], "complete": True}

    def ocr(self):
        return ""

    def android_foreground(self):
        return {}

    def mpris(self):
        return [{"identity": "qqmusic"}]

    def installed_apps(self):
        return []

    def recent_activity(self):
        return []

    def knowledge_search(self, query, limit):
        return []

    def knowledge_remember(self, value, *, domain, source, confidence):
        pass


class AutoConfig(FakeConfig):
    def get(self):
        return {"companion": {"cooldown": 1200},
                "proactive": {"auto_actions": True}}


class RecordingTools(FakeTools):
    def __init__(self):
        self.calls = []
        self.operation_ids = []

    def execute(self, name, arguments, *, operation_id=""):
        self.calls.append((name, arguments))
        self.operation_ids.append(operation_id)
        return {"ok": True, "output": {"name": name}}


class CompanionPerception(FakePerception):
    def __init__(self):
        self.editor = {"id": 7, "pid": 301, "app_id": "code", "title": "Editor"}
        self.document = {"id": 8, "pid": 302, "app_id": "libreoffice", "title": "Notes"}
        self.current = self.editor
        self.selection = "ExampleError: the synthetic example did not finish."

    def focused_window(self):
        return dict(self.current)

    def windows(self):
        return [self.editor, self.document]

    def primary_selection(self):
        return self.selection


class ApplicationTests(unittest.TestCase):
    def test_companion_selection_is_content_bound_and_accepts_one_command(self):
        entered, release = threading.Event(), threading.Event()
        replies = []

        class Model(FakeModel):
            def complete(self, prompt, *, max_tokens, temperature, surface):
                replies.append((surface, prompt))
                entered.set()
                if not release.wait(3):
                    return None
                return {"text": "Check whether the example finished."}

        with tempfile.TemporaryDirectory() as temp:
            perception = CompanionPerception()
            app = Application(config=FakeConfig(), model=Model(), tools=RecordingTools(),
                              perception=perception, state_dir=temp)
            try:
                first = app.companion_selection(7)
                offer = app.snapshot()["last"]["offer"]
                self.assertEqual(first["turn_id"], offer["turn_id"])
                self.assertEqual(offer["commands"][0]["id"], "explain_selection_error")
                self.assertEqual(offer["context"]["kind"], "selection_error")
                self.assertNotIn(perception.selection, str(app.snapshot()))
                self.assertEqual(replies, [])
                perception.selection = "Action items:\n- Review the copy on Friday."
                stale = app.run_companion(first["turn_id"], "explain_selection_error", "en_US")
                self.assertEqual(stale["status"], "context_changed")
                self.assertEqual(replies, [])

                second = app.companion_selection(7)
                turn = second["turn_id"]
                offer = app.snapshot()["last"]["offer"]
                self.assertEqual(offer["context"], {"kind": "selection_tasks"})
                self.assertEqual(offer["commands"][0]["id"], "extract_selection_tasks")
                results = []
                worker = threading.Thread(target=lambda: results.append(
                    app.run_companion(turn, "extract_selection_tasks", "en_US")))
                worker.start()
                try:
                    self.assertTrue(entered.wait(3))
                    replay = app.run_companion(turn, "summarize_selection", "en_US")
                    self.assertEqual(replay["status"], "already_accepted")
                finally:
                    release.set()
                    worker.join(4)
                self.assertEqual(results[0]["status"], "done")
                self.assertEqual(len(replies), 1)
                self.assertIn(perception.selection, replies[0][1])
                self.assertFalse(app.handle_event({"kind": "companion_selection", "commands": []})["ok"])
            finally:
                app.close()

    def test_companion_window_command_targets_a_live_window_and_verifies_focus(self):
        perception = CompanionPerception()

        class Tools(RecordingTools):
            switch = False

            def execute(self, name, arguments, *, operation_id="", authorize=None):
                if authorize is not None and not authorize():
                    return {"ok": False, "meta": {"approval_stale": True}}
                if self.switch:
                    perception.current = perception.editor if arguments["id"] == 7 else perception.document
                return super().execute(name, arguments, operation_id=operation_id)

        with tempfile.TemporaryDirectory() as temp:
            tools = Tools()
            app = Application(config=FakeConfig(), model=FakeModel(), tools=tools,
                              perception=perception, state_dir=temp)
            try:
                def focus(window):
                    perception.current = window
                    return app.handle_event({"kind": "app_open", "window": window})["turn_id"]

                focus(perception.editor)
                self.assertEqual(app.snapshot()["last"]["offer"], {})
                turn = focus(perception.document)
                offer = app.snapshot()["last"]["offer"]
                self.assertEqual(offer["context"]["kind"], "window_handoff")
                self.assertEqual(offer["commands"][0]["id"], "focus:7")
                self.assertEqual(tools.calls, [])
                self.assertEqual(app.run_companion(turn, "focus:7", "en_US")["status"], "not_verified")
                self.assertEqual(tools.calls, [("focus_window", {"id": 7})])

                focus(perception.editor)
                turn = focus(perception.document)
                tools.switch = True
                self.assertEqual(app.run_companion(turn, "focus:7", "en_US")["status"], "done")
                self.assertEqual(perception.focused_window(), perception.editor)
                self.assertEqual(len(tools.calls), 2)

                perception.windows = lambda: [perception.editor]
                focus(perception.editor)
                self.assertEqual(app.snapshot()["last"]["offer"], {})
                self.assertEqual(app.run_companion(turn, "focus:7", "en_US")["status"], "stale")
            finally:
                app.close()

    def test_application_handles_event_without_terminal_adapter(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Application(config=FakeConfig(), model=FakeModel(), tools=FakeTools(),
                              perception=FakePerception(), state_dir=Path(temp),
                              clock=lambda: 1000.0)
            self.addCleanup(app.close)
            result = app.handle_event({"kind": "tick"})
            self.assertIn("turn_id", result)
            self.assertEqual(((result.get("decision") or {}).get("payload") or {}).get("agent"),
                             "music")
            snap = app.snapshot()
            self.assertIn("memory", snap)
            self.assertEqual(len(snap["turns"]), 1)
            app.close()

    def test_shared_memory_is_used_by_runtime(self):
        import tempfile
        from pathlib import Path
        from aif.memory_tiers import TieredMemory

        with tempfile.TemporaryDirectory() as temp:
            memory = TieredMemory(Path(temp) / "shared.sqlite3")
            app = Application(config=FakeConfig(), model=FakeModel(), tools=FakeTools(),
                              perception=FakePerception(), state_dir=Path(temp),
                              memory=memory, clock=lambda: 1000.0)
            self.addCleanup(app.close)
            self.assertIs(app.runtime.memory, memory)
            app.close()

    def test_model_port_is_called_for_deep_speech(self):
        calls = []

        class Model(FakeModel):
            def complete(self, prompt, *, max_tokens, temperature, surface):
                calls.append(surface)
                return {"text": '{"message":"继续听歌","expression":"happy"}'}

        with tempfile.TemporaryDirectory() as temp:
            app = Application(config=FakeConfig(), model=Model(), tools=FakeTools(),
                              perception=FakePerception(), state_dir=Path(temp),
                              clock=lambda: 1000.0)
            self.addCleanup(app.close)
            app.handle_event({"kind": "wake", "text": "你好"})
            for _ in range(50):
                if calls:
                    break
                __import__("time").sleep(0.02)
            self.assertTrue(calls)
            app.close()

    def test_companion_offers_are_contextual_and_cannot_contain_model_commands(self):
        class Model(FakeModel):
            def complete(self, prompt, *, max_tokens, temperature, surface):
                return {"text": '{"message":"一起理一理？","choices":["draft_reply",'
                                '"run_shell","checklist","checklist","debug_plan"]}'}

        with tempfile.TemporaryDirectory() as temp:
            tools = RecordingTools()
            app = Application(config=FakeConfig(), model=Model(), tools=tools,
                              perception=FakePerception(), state_dir=Path(temp),
                              clock=lambda: 1000.0)
            try:
                response = app._speak({"situation": {
                    "identity": {"category": "coding"},
                    "triage": {"mode": "full"}}})
                self.assertEqual(response["choices"], ["checklist", "debug_plan"])
                response = app._fast_speak({
                    "observations": [{"source": "app_open", "payload": {
                        "window": {"app_id": "libreoffice", "title": "Private file.docx"}}}]})
                self.assertEqual(response, {"companion_context": {"kind": "none"}, "commands": []})
                self.assertEqual(tools.calls, [])
            finally:
                app.close()

    def test_unbound_app_open_is_silent_even_when_auto_actions_are_enabled(self):
        class ObservedWindow(FakePerception):
            def focused_window(self):
                return {"id": 7, "app_id": "qqmusic", "title": "QQ音乐"}

        with tempfile.TemporaryDirectory() as temp:
            tools = RecordingTools()
            app = Application(config=AutoConfig(), model=FakeModel(), tools=tools,
                              perception=ObservedWindow(), state_dir=Path(temp),
                              clock=lambda: 1000.0)
            try:
                result = app.handle_event({"kind": "app_open", "window": {
                    "id": 8, "app_id": "code", "title": "Example - Visual Studio Code"}})
                self.assertEqual(result["outcome"]["companion_context"], {"kind": "none"})
                self.assertNotIn("fast_act", result)
                turn_id = result["turn_id"]
                deadline = time.monotonic() + 3
                while True:
                    snapshot = app.snapshot()
                    turn = next(item for item in snapshot["turns"] if item["id"] == turn_id)
                    if turn["status"] != "pending" or time.monotonic() >= deadline:
                        break
                    time.sleep(0.01)
                self.assertEqual(turn["status"], "done")
                self.assertEqual(snapshot["last"]["offer"], {})
                self.assertEqual(snapshot["last"]["message"], "")
                self.assertEqual(tools.calls, [])
            finally:
                app.close()

    def test_decide_attaches_typed_plan_for_critical_action(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Application(config=AutoConfig(), model=FakeModel(), tools=FakeTools(),
                              perception=FakePerception(), state_dir=Path(temp),
                              clock=lambda: 1000.0)
            self.addCleanup(app.close)
            decision = app._decide({
                "identity": {"name": "QQ音乐", "key": "music",
                             "category": "music"},
                "perception": {"functions": ["播放"]},
                "triage": {"reason": "critical:click", "mode": "full"},
                "observations": [{"source": "window",
                                  "payload": {"window": {"id": 7}}}],
            }, app.loop.state)
            self.assertEqual(decision.kind, "act")
            self.assertIn("task_plan", decision.payload)
            self.assertEqual(decision.payload["task_plan"]["nodes"][0]["capability"],
                             "focus_window")
            app.close()

    def test_act_accepts_explicit_task_plan(self):
        from aif.planning import PlanNode, TaskPlan

        with tempfile.TemporaryDirectory() as temp:
            tools = RecordingTools()
            app = Application(config=AutoConfig(), model=FakeModel(), tools=tools,
                              perception=FakePerception(), state_dir=Path(temp),
                              clock=lambda: 1000.0)
            self.addCleanup(app.close)
            plan = TaskPlan("p", "goal", [
                PlanNode("n", "goal", capability="focus_window",
                         arguments={"id": 7})])
            result = app._act({"task_plan": plan.as_dict()})
            self.assertEqual(result["status"], "executed")
            self.assertEqual(tools.calls, [("focus_window", {"id": 7})])
            self.assertEqual(tools.operation_ids, ["plan:p:n"])
            app.close()

    def test_proactive_plan_cannot_partially_execute_before_approval(self):
        from aif.planning import PlanNode, TaskPlan

        with tempfile.TemporaryDirectory() as temp:
            tools = RecordingTools()
            app = Application(config=AutoConfig(), model=FakeModel(), tools=tools,
                              perception=FakePerception(), state_dir=Path(temp))
            try:
                plan = TaskPlan("p", "goal", [
                    PlanNode("first", "open a link", capability="open_url"),
                    PlanNode("second", "home", capability="android_keyevent",
                             arguments={"key": "home"}, depends_on=("first",)),
                ])
                self.assertEqual(app._act({"task_plan": plan.as_dict()})["status"],
                                 "approval")
                self.assertEqual(app._act({"orchestration": {
                    "assignments": [{"agent_key": "android"}]}})["status"], "denied")
                self.assertEqual(tools.calls, [])
            finally:
                app.close()


if __name__ == "__main__":
    unittest.main()
