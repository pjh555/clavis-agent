"""Exercise races with events as barriers, not assumed provider speeds."""
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from aif.action_context import ActionContext, action_scope
from aif.desktop.system import SYSTEM_TOOLS
from aif.realtime.brain import Sentences
from aif.realtime.events import Events
from aif.realtime.session import RealtimeSession, stop_phrase


class Mic:
    def __init__(self, **callbacks):
        self.__dict__.update(callbacks)
        self.interrupted = threading.Event()
        self.rendered = []
        self.idle = threading.Event()

    def start(self):
        pass

    def speak(self, phrase, cancelled):
        self.rendered.append(phrase)
        self.idle.set()
        cancelled.wait(2)

    def interrupt(self):
        self.interrupted.set()

    def close(self):
        pass


class DuplexSessionTests(unittest.TestCase):
    def create(self, brain, microphone=Mic, **kwargs):
        def make(**args):
            self.mic = microphone(**args)
            return self.mic

        self.watch = SimpleNamespace(context=lambda: {"version": 3}, close=Mock(), stop=Mock())
        self.live = RealtimeSession(brain, audio_factory=make, watch_factory=lambda emit: self.watch, **kwargs)
        self.addCleanup(self.live.close)
        self.assertEqual(self.live.recv(1)["type"], "session.ready")

    def until(self, kind, timeout=2.0):
        deadline = time.monotonic() + timeout
        seen = []
        while (left := deadline - time.monotonic()) > 0:
            event = self.live.recv(left)
            if not event:
                break
            seen.append(event)
            if event["type"] == kind:
                return event
        self.fail(f"missing {kind}, got {seen}")

    def test_new_turn_does_not_wait_for_a_blocked_provider(self):
        release, drained = threading.Event(), threading.Event()
        calls = []

        def brain(turn, emit, context):
            calls.append(turn)
            self.assertEqual(context()["version"], 3)
            if turn.text == "old":
                emit({"type": "delta", "text": "first"})
                release.wait(3)
                emit({"type": "delta", "text": "obsolete"})
                drained.set()
            return {"text": turn.text}

        self.create(brain)
        self.addCleanup(release.set)
        self.live.handle({"type": "text", "text": "old"})
        old = self.until("response.delta")
        self.live.handle({"type": "text", "text": "new"})
        self.assertEqual(self.until("turn.cancelled")["turn_id"], old["turn_id"])
        self.assertTrue(calls[0].cancelled.is_set())
        self.assertEqual(self.until("response.done")["text"], "new")
        self.until("turn.done")
        release.set()
        self.assertTrue(drained.wait(1))
        self.assertIsNone(self.live.recv(0.04))

    def test_playback_starts_before_generation_ends_and_voice_interrupts(self):
        running, exit_provider = threading.Event(), threading.Event()
        received = []
        def brain(turn, stream, context):
            received.append(turn)
            stream({"type": "delta", "text": "现在打开。"})
            running.set()
            exit_provider.wait(3)
            return {"text": "现在打开。"}

        self.create(brain)
        self.addCleanup(exit_provider.set)
        self.live.handle({"type": "audio.start"})
        self.until("audio.started")
        self.live.handle({"type": "text", "text": "请演示"})
        self.assertTrue(running.wait(1))
        self.assertTrue(self.mic.idle.wait(1))
        self.mic.on_start()
        self.assertTrue(self.mic.interrupted.is_set())
        self.assertTrue(received[0].cancelled.is_set())
        self.assertEqual(self.until("turn.cancelled")["reason"], "barge_in")
        self.mic.on_final("停止！")
        self.until("stopped")
        self.assertEqual(len(received), 1)
        self.assertEqual(self.mic.rendered, ["现在打开。"])

    def test_late_voice_result_after_stop_is_discarded(self):
        brain = Mock(return_value={"text": "hi"})
        self.create(brain)
        self.live.handle({"type": "audio.start"})
        self.until("audio.started")
        self.mic.on_start()
        self.mic.on_partial("打开")
        self.assertEqual(self.until("speech.partial")["text"], "打开")
        self.live.handle({"type": "stop"})
        self.mic.on_final("打开软件")
        self.until("stopped")
        self.assertIsNone(self.live.recv(0.04))
        brain.assert_not_called()
        self.mic.on_start()
        self.mic.on_final("你好")
        self.until("response.done")
        self.assertTrue(brain.call_args.args[0].voice)

    def test_mic_epoch_on_restart_and_disconnect(self):
        self.create(Mock(return_value={"text": "hi"}))
        self.live.handle({"type": "audio.start"})
        self.until("audio.started")
        previous = self.mic
        previous.on_closed()
        self.until("audio.stopped")
        self.live.handle({"type": "audio.start"})
        self.until("audio.started")
        previous.on_start()
        previous.on_final("late")
        self.assertIsNone(self.live.recv(0.05))
        self.assertTrue(self.live.close())
        self.live.handle({"type": "text", "text": "after close"})
        self.assertIsNone(self.live.recv(0.1))

    def test_stream_filters_internal_reasoning_and_tool_values(self):
        def brain(turn, emit, context):
            emit({"type": "reasoning", "text": "internal"})
            emit({"type": "tool_start", "id": "1", "name": "echo", "arguments": {"value": "secret"}})
            emit({"type": "tool_result", "id": "1", "name": "echo", "ok": True, "output": "secret"})
            return {"text": "ok"}

        self.create(brain)
        self.live.handle({"type": "text", "text": "hello"})
        events = [self.live.recv(1) for _ in range(5)]
        self.assertEqual([item["type"] for item in events],
                         ["turn.started", "tool.start", "tool.result", "response.done", "turn.done"])
        self.assertNotIn("secret", str(events))
        self.assertNotIn("internal", str(events))

    def test_shutdown_during_tool_and_error_recovery(self):
        held, cancelled = threading.Event(), threading.Event()

        def brain(turn, emit, context):
            if turn.text == "fail":
                raise ValueError("provider configuration")
            held.set()
            if turn.cancelled.wait(1):
                cancelled.set()
            return {}

        self.create(brain)
        self.live.handle({"type": "text", "text": "fail"})
        self.assertEqual(self.until("error")["code"], "inference_error")
        self.live.handle({"type": "text", "text": "wait"})
        self.assertTrue(held.wait(1))
        self.assertTrue(self.live.close())
        self.assertTrue(cancelled.is_set())

    def test_invalid_inputs_do_not_execute_or_mutate(self):
        brain = Mock()
        self.create(brain)
        for msg in ({"type": "text", "text": 23}, {"type": "text", "text": "x" * 8193},
                    {"type": "tool", "name": "click"}, {"type": "approve"}):
            self.live.handle(msg)
            self.until("error")
        brain.assert_not_called()

    def test_stop_only_matches_complete_utterance(self):
        for word in ("停", "暂 停 一 下。", "暂停一下。", "Stop!", "别说了"):
            self.assertTrue(stop_phrase(word))
        self.assertFalse(stop_phrase("告诉我停车场在哪里"))

    def test_bounded_events_report_gaps_and_never_repeat_deltas(self):
        events = Events("s", capacity=2)
        for i in range(10):
            events.emit("ui.delta", {"revision": i})
        self.assertEqual(events.recv(0)["dropped_before"], 8)
        self.assertEqual(events.recv(0)["revision"], 9)
        events.emit("response.delta", {"text": "late"}, "t")
        events.emit("turn.cancelled", {}, "t")
        self.assertEqual(events.recv(0)["type"], "turn.cancelled")
        self.assertIsNone(events.recv(0))

    def test_sentences_and_final_suffix(self):
        sentences = Sentences()
        self.assertEqual(sentences.feed("第一"), [])
        self.assertEqual(sentences.feed("句。二"), ["第一句。"])
        self.assertEqual(sentences.finish("第一句。二。"), ["二。"])
        self.assertEqual(Sentences().finish("没有流式输出"), ["没有流式输出"])

    def test_cancel_between_move_and_click(self):
        stop = threading.Event()
        commands = []
        def run(command, config):
            commands.append(command)
            stop.set()
            return {"ok": True}
        service = SimpleNamespace(error=lambda msg: {"ok": False, "error": msg}, run_command=run)
        with action_scope(ActionContext("op", "task", "session", stop.is_set)):
            result = SYSTEM_TOOLS["desktop_click"](service, "desktop_click", {}, {"x": 2, "y": 4}, "s", {})
        self.assertFalse(result["ok"])
        self.assertEqual([cmd[1] for cmd in commands], ["mousemove"])

    def test_stop_withdraws_pending_approval_after_playback(self):
        cancel_task = Mock(return_value=True)
        self.create(Mock(return_value={"text": "请确认", "task_id": "t", "status": "waiting_confirmation"}),
                    cancel_task=cancel_task)
        self.live.handle({"type": "text", "text": "按下按钮"})
        self.until("turn.done")
        self.live.handle({"type": "stop"})
        self.assertTrue(self.until("approval.revoked")["ok"])
        cancel_task.assert_called_once_with("t")

    def test_audio_disabled_does_not_block_transcription(self):
        self.create(Mock(return_value={"text": "内容"}), auto_speak=False)
        self.live.handle({"type": "audio.start"})
        self.until("audio.started")
        self.mic.on_start()
        self.mic.on_final("测试")
        self.until("turn.done")
        self.assertEqual(self.mic.rendered, [])
