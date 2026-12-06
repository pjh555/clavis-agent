from __future__ import annotations

import time
import unittest

from aif.terminal.voice_runtime import VoiceRuntime


class VoiceRuntimeTests(unittest.TestCase):
    def make(self) -> VoiceRuntime:
        return VoiceRuntime(
            state_dir="/tmp",
            load_config=lambda: {"voice": {}},
            deepseek_ready=lambda config: False,
            deepseek_provider=lambda config: None,
            graphical_env=lambda: {},
            wake_event=lambda text: None,
            vosk_lib=lambda: None,
            vosk_model=lambda: None,
        )

    def test_normalize_and_match(self):
        runtime = self.make()
        self.assertEqual(runtime.normalize("你好，Clavis!"), "你好clavis")
        self.assertTrue(runtime.matches("你好 clavis", "你好 Clavis"))
        self.assertTrue(runtime.matches("hey clavis", "clavis"))
        self.assertFalse(runtime.matches("你好呀朋友", "你好 Clavis"))

    def test_wake_start_without_model_reports_error(self):
        runtime = self.make()
        result = runtime.wake_start({"voice": {"wake_word": "你好"}})
        self.assertTrue(result["ok"])
        deadline = time.time() + 1
        while runtime.wake_state["active"] and time.time() < deadline:
            time.sleep(0.01)
        self.assertFalse(runtime.wake_state["active"])

    def test_wake_ack_and_voice_stop(self):
        runtime = self.make()
        runtime.wake_state.update({"detected": True, "text": "hello", "count": 1})
        ack = runtime.wake_ack()
        self.assertFalse(ack["state"]["detected"])
        self.assertEqual(ack["state"]["text"], "")
        runtime.stop_voice()
        self.assertTrue(runtime.voice_state["stop"])

    def test_disabled_voice_rejects_tts_and_listen(self):
        runtime = self.make()
        tts = runtime.tts_speak({"voice": {"enabled": False}}, "hello")
        self.assertFalse(tts["ok"])
        listen = runtime.listen({"voice": {"enabled": False}})
        self.assertFalse(listen["ok"])

    def test_tts_clean_strips_markdown(self):
        runtime = self.make()
        self.assertEqual(runtime._tts_clean("**hi** `code`"), "hi code")
        runtime.voice_dir.mkdir(parents=True, exist_ok=True)
        self.assertEqual(runtime.voice_dir.name, "voice")

    def test_close_stops_threads(self):
        runtime = self.make()
        runtime.wake_start({})
        runtime.close()
        self.assertTrue(runtime.voice_state["stop"])
        self.assertFalse(runtime.wake_state["active"])


if __name__ == "__main__":
    unittest.main()
