import unittest

from aif.intent import IntentRuntime, InteractionState, build_context
from aif.perception import Observation, extract_references
from aif.protocol import IntentKind, Modality, ObjectReference


class IntentTests(unittest.TestCase):
    def setUp(self):
        self.runtime = IntentRuntime()
        self.context = build_context(
            "s", "d",
            environment={"windows": [
                {"id": 7, "title": "终端", "app_id": "kitty", "is_focused": True},
                {"id": 8, "title": "浏览器", "app_id": "firefox", "is_focused": False},
            ], "installed_apps": [{"name": "网易云音乐", "id": "netease-cloud-music.desktop"}]},
        )

    def classify(self, text):
        return self.runtime.classifier.classify(text)

    def test_open_app(self):
        intent = self.classify("打开网易云音乐")
        self.assertEqual(intent.kind, IntentKind.OPEN_APP)
        self.assertEqual(intent.slots["name"], "网易云音乐")
        self.assertGreaterEqual(intent.confidence, 0.75)

    def test_search(self):
        intent = self.classify("搜索 DeepSeek V4.1 的新功能")
        self.assertEqual(intent.kind, IntentKind.SEARCH_WEB)
        self.assertIn("DeepSeek", intent.slots["query"])

    def test_compound_app_task_is_not_just_open_app(self):
        intent = self.classify("打开QQ音乐播放许嵩的歌")
        self.assertEqual(intent.kind, IntentKind.APP_TASK)
        self.assertEqual(self.classify("打开QQ音乐").kind, IntentKind.OPEN_APP)
        self.assertEqual(self.classify("打开QQ音乐").slots["name"], "QQ音乐")
        # "浏览器" contains the action verb "浏览"; it is still a plain app.
        browser = self.classify("打开浏览器")
        self.assertEqual(browser.kind, IntentKind.OPEN_APP)
        self.assertEqual(browser.slots["name"], "浏览器")

    def test_deictic_open_goal_resolves_to_context_app(self):
        from aif.cognitive.planner import _resolved_open_goal
        from aif.protocol import Intent, InteractionContext

        context = InteractionContext(
            active_app="ai.opencode.desktop",
            environment={"installed_apps": [{"name": "王者荣耀"}]},
            history=[{"role": "assistant", "content": "王者荣耀是一款 MOBA 手游。"}])
        intent = Intent(utterance="打开它")
        self.assertEqual(_resolved_open_goal(intent, context), "打开 王者荣耀")
        intent = Intent(utterance="打开王者荣耀")
        self.assertEqual(_resolved_open_goal(intent, context), "打开王者荣耀")

    def test_compound_android_plan_uses_app_task(self):
        from aif.cognitive.planner import Planner

        context = build_context(
            "s2", "d2",
            environment={"android": {"apps": [
                {"name": "QQ音乐", "package": "com.tencent.qqmusic"}]}},
        )
        plan = Planner().plan(self.classify("打开QQ音乐播放许嵩的歌"), context)
        self.assertTrue(plan.direct)
        self.assertEqual(plan.steps[0].capability, "app_task")
        self.assertEqual(plan.steps[0].arguments["goal"], "打开QQ音乐播放许嵩的歌")
        self.assertFalse(plan.steps[0].requires_confirmation)

        risky = Planner().plan(self.classify("打开QQ音乐给张三发送消息"), context)
        self.assertTrue(risky.steps[0].requires_confirmation)
        self.assertEqual(risky.steps[0].risk.value, "high")

    def test_compound_desktop_goal_falls_back_to_model(self):
        from aif.cognitive.planner import Planner

        plan = Planner().plan(self.classify("打开WPS并总结文档"), self.context)
        self.assertFalse(plan.direct)

    def test_read_url_both_orders(self):
        for text in ("读一下 https://example.com/a", "https://example.com/a 总结一下"):
            intent = self.classify(text)
            self.assertEqual(intent.kind, IntentKind.READ_URL, text)
            self.assertEqual(intent.slots["url"], "https://example.com/a")

    def test_volume(self):
        intent = self.classify("把音量调到 30%")
        self.assertEqual(intent.kind, IntentKind.AUDIO_CONTROL)
        self.assertEqual(intent.slots["percent"], 30)

    def test_confirm_and_cancel(self):
        self.assertEqual(self.classify("确认").kind, IntentKind.CONFIRM)
        self.assertEqual(self.classify("算了，取消").kind, IntentKind.CANCEL)

    def test_chat_default(self):
        intent = self.classify("今天天气怎么样")
        self.assertEqual(intent.kind, IntentKind.CHAT)
        self.assertFalse(intent.needs_plan)

    def test_deictic_window_resolution(self):
        intent = self.runtime.interpret(
            Observation(text="关闭这个窗口", modalities=[Modality.KEYBOARD],
                        references=[]), self.context)
        self.assertEqual(intent.kind, IntentKind.CONTROL_WINDOW)
        self.assertTrue(any(ref.kind == "window" and ref.uri == "7"
                            for ref in intent.object_refs))

    def test_application_reference(self):
        refs = self.runtime.resolver.resolve("帮我打开网易云音乐", self.context)
        self.assertTrue(any(ref.kind == "app" and ref.label == "网易云音乐" for ref in refs))

    def test_reference_extraction(self):
        refs = extract_references("看看 /home/xiaomi/a.txt 和 https://example.com/x")
        kinds = {ref.kind for ref in refs}
        self.assertEqual(kinds, {"file", "url"})

    def test_state_machine_rejects_invalid(self):
        machine = self.runtime.machine
        self.assertEqual(machine.state, InteractionState.IDLE)
        machine.transition(InteractionState.EXECUTING, "skip")
        self.assertEqual(machine.state, InteractionState.IDLE)

    def test_translate_intent(self):
        intent = self.classify("翻译屏幕")
        self.assertEqual(intent.kind, IntentKind.TRANSLATE)
        self.assertEqual(intent.slots["mode"], "screen")

        intent = self.classify("翻译成英文：你好，世界")
        self.assertEqual(intent.kind, IntentKind.TRANSLATE)
        self.assertEqual(intent.slots["target_language"], "en")
        self.assertEqual(intent.slots["text"], "你好，世界")

    def test_transfer_intent(self):
        intent = self.classify("发送文件 /home/xiaomi/a.txt 到手机")
        self.assertEqual(intent.kind, IntentKind.TRANSFER)
        self.assertEqual(intent.slots["direction"], "send")
        self.assertEqual(intent.slots["path"], "/home/xiaomi/a.txt")

        intent = self.classify("接收手机文件")
        self.assertEqual(intent.kind, IntentKind.TRANSFER)
        self.assertEqual(intent.slots["direction"], "receive")

    def test_translate_and_transfer_are_direct(self):
        from aif.cognitive.planner import Planner

        planner = Planner()
        translate = planner.plan(self.classify("翻译屏幕"), self.context)
        self.assertTrue(translate.direct)
        self.assertEqual(translate.steps[0].capability, "translate_screen")

        text = planner.plan(self.classify("翻译成英文：你好"), self.context)
        self.assertTrue(text.direct)
        self.assertEqual(text.steps[0].capability, "translate_text")

        transfer = planner.plan(self.classify("发送文件 /home/xiaomi/a.txt 到手机"),
                                self.context)
        self.assertTrue(transfer.direct)
        self.assertEqual(transfer.steps[0].capability, "send_file_to_device")


if __name__ == "__main__":
    unittest.main()
