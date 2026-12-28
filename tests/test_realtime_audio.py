"""Exercise actual PCM framing, callbacks, cancellation and playback ownership."""
from __future__ import annotations

import json
from pathlib import Path
import queue
import struct
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from aif.realtime.audio import DuplexAudio
from aif.terminal.voice_runtime import VoiceRuntime


class Recorder:
    def __init__(self):
        self.frames = queue.Queue()
        self.stdout = self
        self.code = None
        self.closed = False

    def feed(self, level, count):
        for _ in range(count):
            self.frames.put(struct.pack("<hh", level, -level) * 160)

    def read(self, count):
        return self.frames.get(timeout=4)

    def kill(self):
        self.code = -9
        self.frames.put(b"")

    def wait(self, timeout):
        return self.code

    def poll(self):
        return self.code

    def close(self):
        self.closed = True


class Vosk:
    def __init__(self):
        self.live = set()
        self.text = "暂停"

    def vosk_recognizer_new(self, model, rate):
        obj = object()
        self.live.add(obj)
        return obj

    def vosk_recognizer_free(self, obj):
        self.live.remove(obj)

    def vosk_recognizer_accept_waveform(self, obj, data, count):
        return 0

    def vosk_recognizer_partial_result(self, obj):
        return json.dumps({"partial": self.text[:1]}).encode()

    def vosk_recognizer_final_result(self, obj):
        return json.dumps({"text": self.text}).encode()


class DuplexAudioTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.vosk = Vosk()
        self.voice = VoiceRuntime(
            state_dir=temp.name, load_config=lambda: {}, deepseek_ready=lambda _: True,
            deepseek_provider=lambda _: None, graphical_env=lambda: {}, wake_event=lambda _: None,
            vosk_lib=lambda: self.vosk, vosk_model=lambda: 1)
        self.voice.tts_speak = Mock(return_value={
            "ok": True, "output": {"path": str(self.voice.voice_dir / "speech.wav")}})
        self.mic, self.player = Recorder(), Recorder()
        self.inputs = queue.Queue()
        self.events = []
        self.started = threading.Event()
        self.playing = threading.Event()
        self.err = threading.Event()
        self.closed = threading.Event()
        self.opts = {"enabled": True, "vad_threshold": 300, "vad_silence_ms": 200}
        self.spawned = []
        self.errors = []
        player = patch("aif.realtime.audio.shutil.which", return_value="/usr/bin/paplay")
        player.start()
        self.addCleanup(player.stop)
        self.audio = DuplexAudio(
            self.voice, {"voice": self.opts}, popen=self.spawn,
            on_start=self.on_start, on_partial=self.events.append,
            on_final=self.inputs.put, on_error=self.error, on_closed=self.closed.set)
        self.addCleanup(self.audio.close)

    def spawn(self, args, **kwargs):
        self.spawned.append(args)
        if args[0] == "parecord":
            return self.mic
        self.playing.set()
        return self.player

    def on_start(self):
        self.events.append("start")
        self.started.set()

    def error(self, text):
        self.errors.append(text)
        self.err.set()

    def say(self):
        self.mic.feed(1000, 6)
        self.mic.feed(0, 12)

    def speaker(self, text="开始播报"):
        interrupted = threading.Event()
        errors = []

        def speak():
            try:
                self.audio.speak(text, interrupted)
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=speak, daemon=True)
        worker.start()
        self.addCleanup(interrupted.set)
        return worker, interrupted, errors

    def test_microphone_is_opt_in_and_disabled_voice_stays_closed(self):
        self.assertEqual(self.spawned, [])
        self.opts["enabled"] = False
        with self.assertRaises(RuntimeError):
            self.audio.start()
        with self.assertRaises(RuntimeError):
            self.audio.speak("hello", threading.Event())
        self.assertEqual(self.spawned, [])

    def test_unavailable_local_model_never_switches_to_cloud(self):
        self.voice._vosk_model = lambda: None
        with self.assertRaisesRegex(RuntimeError, "Vosk"):
            self.audio.start()
        self.assertEqual(self.spawned, [])

    def test_monitor_source_is_rejected(self):
        self.opts["source"] = "speakers.monitor"
        with self.assertRaises(RuntimeError):
            self.audio.start()
        self.assertEqual(self.spawned, [])

    def test_two_utterances_preserve_one_recording_process(self):
        self.opts["source"] = "echo_cancel_source"
        self.audio.start()
        self.mic.feed(5000, 2)  # 40 ms transient must not trigger.
        self.mic.feed(0, 30)
        self.say()
        self.assertEqual(self.inputs.get(timeout=2), "暂停")
        self.vosk.text = "停止"
        self.say()
        self.assertEqual(self.inputs.get(timeout=2), "停止")
        self.assertEqual(self.events, ["start", "暂", "start", "停"])
        self.assertEqual(len(self.spawned), 1)
        self.assertIn("--device=echo_cancel_source", self.spawned[0])
        self.assertIn("--property=filter.want=echo-cancel", self.spawned[0])
        self.audio.close()
        self.audio.close()
        self.assertTrue(self.mic.closed)
        self.assertFalse(self.closed.is_set())
        self.assertFalse(self.vosk.live)
        self.assertFalse(self.errors)

    def test_voice_onset_interrupts_playback_before_end_of_speech(self):
        self.audio.start()
        worker, _, errors = self.speaker()
        self.assertTrue(self.playing.wait(2))
        self.mic.feed(1200, 3)
        self.assertTrue(self.started.wait(2))
        self.assertTrue(self.inputs.empty())
        self.assertEqual(self.player.poll(), -9)
        self.assertIsNone(self.mic.poll())
        self.mic.feed(0, 12)
        self.assertEqual(self.inputs.get(timeout=2), "暂停")
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])

    def test_external_cancellation_stops_player_even_without_microphone(self):
        worker, cancel, errors = self.speaker()
        self.assertTrue(self.playing.wait(2))
        cancel.set()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.player.poll(), -9)
        self.assertEqual(errors, [])

    def test_late_synthesis_never_plays_after_interruption(self):
        started, release, finished = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def slow(config, text):
            started.set()
            release.wait(3)
            finished.set()
            return {"ok": True, "output": {"path": str(self.voice.voice_dir / "old.wav")}}

        self.voice.tts_speak.side_effect = slow
        worker, _, errors = self.speaker()
        self.assertTrue(started.wait(2))
        self.audio.interrupt()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        release.set()
        self.assertTrue(finished.wait(1))
        self.assertFalse(self.spawned)
        self.assertFalse(errors)

    def test_explicit_cloud_asr_does_not_block_barge_in_or_replay_stale_text(self):
        cloud = DuplexAudio(
            self.voice, {"voice": {**self.opts, "stt_engine": "deepseek"}},
            popen=self.spawn, on_start=self.on_start, on_partial=self.events.append,
            on_final=self.inputs.put, on_error=self.error, on_closed=self.closed.set)
        self.addCleanup(cloud.close)
        waiting, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        wavs = []

        def recognize(config, wav):
            wavs.append(wav)
            if len(wavs) == 1:
                waiting.set()
                release.wait(3)
                return "已撤回"
            return "新指令"

        self.voice._deepseek_asr = recognize
        cloud.start()
        self.say()
        self.assertTrue(waiting.wait(2))
        self.started.clear()
        self.say()
        self.assertTrue(self.started.wait(2))
        release.set()
        self.assertEqual(self.inputs.get(timeout=2), "新指令")
        self.assertTrue(all(wav.startswith(b"RIFF") for wav in wavs))
        self.assertEqual(self.events, ["start", "start"])

    def test_empty_recognition_resumes_readiness(self):
        self.vosk.text = ""
        self.audio.start()
        self.say()
        self.assertEqual(self.inputs.get(timeout=2), "")
        self.vosk.text = "再来一次"
        self.say()
        self.assertEqual(self.inputs.get(timeout=2), "再来一次")

    def test_echo_text_does_not_create_a_new_command(self):
        self.vosk.text = "刚才播报的句子"
        self.audio.start()
        worker, _, errors = self.speaker(self.vosk.text)
        self.assertTrue(self.playing.wait(2))
        self.say()
        self.assertEqual(self.inputs.get(timeout=2), "")
        worker.join(1)
        self.assertFalse(errors)

    def test_overlong_utterance_is_not_executed_in_fragments(self):
        self.opts["max_seconds"] = 2
        self.audio.start()
        self.mic.feed(1000, 130)
        self.mic.feed(0, 15)
        self.assertEqual(self.inputs.get(timeout=2), "")
        self.assertTrue(self.err.is_set())
        self.say()
        self.assertEqual(self.inputs.get(timeout=2), "暂停")

    def test_microphone_disconnection_cleans_up(self):
        self.audio.start()
        self.mic.frames.put(b"")
        self.assertTrue(self.err.wait(2))
        self.assertTrue(self.closed.wait(2))
        self.assertEqual(len(self.errors), 1)
        self.assertIsNotNone(self.mic.poll())
        with self.assertRaises(RuntimeError):
            self.audio.start()

    def test_failed_recognizer_does_not_kill_the_microphone(self):
        self.audio.start()
        with patch.object(self.vosk, "vosk_recognizer_accept_waveform", return_value=-1):
            self.say()
            self.assertEqual(self.inputs.get(timeout=2), "")
            self.assertTrue(self.err.wait(1))
        self.say()
        self.assertEqual(self.inputs.get(timeout=2), "暂停")
        self.assertFalse(self.closed.is_set())

    def test_cannot_start_a_second_microphone(self):
        self.audio.start()
        with self.assertRaises(RuntimeError):
            self.audio.start()
        self.assertEqual(len(self.spawned), 1)
        self.say()
        self.assertEqual(self.inputs.get(timeout=2), "暂停")

    def test_system_espeak_is_usable_without_bundled_binary(self):
        with patch("aif.terminal.voice_runtime.ESPEAK_ROOT", Path("/path/not/present")), \
                patch("aif.terminal.voice_runtime.shutil.which", return_value="/usr/bin/espeak-ng"):
            self.assertEqual(self.voice._speech_engine({"voice": {"tts_engine": "espeak"}}, "tts"),
                             "local")
            self.assertEqual(self.voice._espeak_binary(), "/usr/bin/espeak-ng")

    def test_pcm_interrupts_the_live_session_and_drops_late_inference(self):
        from aif.realtime.session import RealtimeSession

        turns = []

        def model(turn, emit, context):
            turns.append(turn)
            emit({"type": "delta", "text": "我正在查看窗口。"})
            turn.cancelled.wait(3)
            emit({"type": "delta", "text": "旧的输出。"})
            return {"text": "已停止"}

        session = RealtimeSession(
            model, audio_factory=lambda **hooks: DuplexAudio(
                self.voice, {"voice": self.opts}, popen=self.spawn, **hooks),
            watch_factory=lambda emit: Mock())
        self.addCleanup(session.close)

        def expect(name):
            for _ in range(24):
                item = session.recv(timeout=2)
                self.assertIsNotNone(item, name)
                self.assertNotEqual(item.get("text"), "旧的输出。")
                if item["type"] == name:
                    return item
            self.fail(name)

        session.handle({"type": "audio.start"})
        expect("audio.started")
        session.handle({"type": "text", "text": "查看当前窗口"})
        self.assertTrue(self.playing.wait(2))
        self.mic.feed(1200, 3)
        self.assertEqual(expect("turn.cancelled")["reason"], "barge_in")
        self.assertTrue(turns[0].cancelled.is_set())
        self.assertEqual(self.player.poll(), -9)
        self.mic.feed(0, 12)
        self.assertEqual(expect("speech.final")["text"], "暂停")
        expect("stopped")
        session.handle({"type": "ping"})
        expect("pong")
        self.assertEqual(len(turns), 1)

    def test_device_open_cancelled_during_model_load(self):
        active = threading.Event()
        active.set()

        def load():
            active.clear()
            return 1

        self.voice._vosk_model = load
        candidate = DuplexAudio(
            self.voice, {"voice": self.opts}, popen=self.spawn, is_active=active.is_set,
            on_start=self.on_start, on_partial=self.events.append,
            on_final=self.inputs.put, on_error=self.error, on_closed=self.closed.set)
        self.addCleanup(candidate.close)
        candidate.start()
        self.assertFalse(self.spawned)
        self.assertFalse(self.closed.is_set())

    def test_synthesis_timeout_does_not_block_later_requests(self):
        resume = threading.Event()
        self.addCleanup(resume.set)
        self.voice.tts_speak.side_effect = lambda *_: resume.wait(3)
        with patch("aif.realtime.audio._RENDER_TIMEOUT", 0):
            with self.assertRaisesRegex(RuntimeError, "合成超时"):
                self.audio.speak("慢速请求", threading.Event())
        self.assertFalse(self.spawned)
        self.voice.tts_speak.side_effect = None
        worker, cancel, errors = self.speaker()
        self.assertTrue(self.playing.wait(2))
        cancel.set()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertFalse(errors)
        resume.set()

    def test_playback_timeout_reaps_player(self):
        with patch("aif.realtime.audio._PLAYBACK_TIMEOUT", -1):
            with self.assertRaisesRegex(RuntimeError, "播放失败"):
                self.audio.speak("播放请求", threading.Event())
        self.assertEqual(self.player.poll(), -9)
