"""Opt-in, local duplex audio for one realtime session.

The microphone never waits for ASR, model inference, synthesis or playback.
PulseAudio's echo filter is a request, not a guarantee. Use headphones or set
voice.source to the system's echo-cancelled microphone when using speakers.
"""
from __future__ import annotations

import array
import json
import queue
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable

from ..terminal.voice_runtime import ASR_MAX_SECONDS, VoiceRuntime

_RENDER_TIMEOUT = 30.0
_PLAYBACK_TIMEOUT = 60.0
_RATE = 16000
_FRAME_MS = 20
_FRAME_BYTES = _RATE * 2 * _FRAME_MS // 1000
_ECHO_FILTER = "--property=filter.want=echo-cancel"


class _Vosk:
    """One native recognizer per utterance, owned by the ASR worker."""

    def __init__(self, lib, model):
        self.lib = lib
        self.handle = lib.vosk_recognizer_new(model, float(_RATE))
        if not self.handle:
            raise RuntimeError("无法创建实时语音识别器")
        self.parts: list[str] = []

    def accept(self, data: bytes) -> str:
        status = self.lib.vosk_recognizer_accept_waveform(self.handle, data, len(data))
        if status < 0:
            raise RuntimeError("语音识别失败")
        if status:
            raw = self.lib.vosk_recognizer_result(self.handle)
            self.parts.append(json.loads(raw or b"{}").get("text", ""))
            return " ".join(self.parts).strip()
        raw = self.lib.vosk_recognizer_partial_result(self.handle)
        partial = json.loads(raw or b"{}").get("partial", "")
        return " ".join([*self.parts, partial]).strip()

    def finish(self) -> str:
        raw = self.lib.vosk_recognizer_final_result(self.handle)
        return " ".join([*self.parts, json.loads(raw or b"{}").get("text", "")]).strip()

    def close(self) -> None:
        self.lib.vosk_recognizer_free(self.handle)


class DuplexAudio:
    """Call start only on explicit microphone opt-in. Output works independently."""

    def __init__(self, voice: VoiceRuntime, config: dict, *,
                 on_start: Callable[[], None], on_partial: Callable[[str], None],
                 on_final: Callable[[str], None], on_error: Callable[[str], None],
                 on_closed: Callable[[], None] | None = None,
                 is_active: Callable[[], bool] = lambda: True,
                 popen: Callable = subprocess.Popen):
        self.voice, self.config = voice, config
        self.options = voice.voice_config(config)
        self.on_start, self.on_partial = on_start, on_partial
        self.on_final, self.on_error = on_final, on_error
        self.on_closed = on_closed
        self._is_active = is_active
        self._popen = popen
        self._lock = threading.RLock()
        # Serialize endpoint callbacks across the VAD and ASR workers only.
        self._delivery = threading.RLock()
        self._closed = threading.Event()
        self._recorder = self._player = None
        self._workers: list[threading.Thread] = []
        self._speech_id = 0
        self._output_id = 0
        self._frames: queue.Queue[tuple[int, bytes | None]]
        self._echo_reference = ""
        self._cloud = self.options.get("stt_engine") == "deepseek"
        self._render_slots = threading.BoundedSemaphore(2)
        self._last_text = ""
        self._last_end = 0.0

    def start(self) -> None:
        """Start one persistent recording. Automatic recognition stays on-device."""
        if self.options.get("enabled") is False:
            raise RuntimeError("语音功能未启用")
        if not self._is_active():
            return
        source = str(self.options.get("source") or "")
        if source.endswith(".monitor") or source == "@DEFAULT_MONITOR@":
            raise RuntimeError("实时对话需要麦克风输入，不能选择系统输出监视源")
        if self._cloud:
            if not self.voice._deepseek_ready(self.config):
                raise RuntimeError("配置的云端语音识别不可用")
        else:
            self._lib, self._model = self.voice._vosk_lib(), self.voice._vosk_model()
            if not self._lib or not self._model:
                raise RuntimeError("请安装 Vosk 库和本地识别模型，或显式配置云端语音识别")
        self._threshold = max(150, int(self.options.get("vad_threshold") or 500))
        self._silence = max(200, min(2500, int(self.options.get("vad_silence_ms") or 450)))
        self._limit = 1000 * max(2, min(ASR_MAX_SECONDS, int(self.options.get("max_seconds") or 20)))
        command = ["parecord", "--raw", "--format=s16le", "--rate=16000", "--channels=1",
                   "--latency-msec=40", "--process-time-msec=20", _ECHO_FILTER]
        if source:
            command.append("--device=" + source)
        # Local model loading can outlive audio.stop or an entire connection.
        if not self._is_active():
            return
        with self._lock:
            if self._closed.is_set() or self._workers:
                raise RuntimeError("录音会话已启动或关闭")
            # Bound the backlog even if the cloud recognizer stalls.
            self._frames = queue.Queue(maxsize=self._limit // _FRAME_MS + 16)
            try:
                self._recorder = self._popen(
                    command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, env=self.voice._graphical_env())
            except OSError as exc:
                raise RuntimeError("无法启动 parecord，请检查麦克风与音频服务") from exc
            for name, target in (("asr", self._recognize), ("mic", self._capture)):
                worker = threading.Thread(target=target, name="clavis-" + name, daemon=True)
                self._workers.append(worker)
                worker.start()

    def _begin(self, prefix: bytes) -> int:
        # Discard backlog before a new utterance. Never replay an older delayed
        # command after the user has interrupted it.
        with self._delivery:
            with self._lock:
                if self._closed.is_set():
                    return 0
                self._speech_id += 1
                current = self._speech_id
                echo = self._player is not None or time.monotonic() - self._last_end < 0.6
                self._echo_reference = self._last_text if echo else ""
            self.interrupt()
            self.on_start()
        while True:
            try:
                self._frames.get_nowait()
            except queue.Empty:
                break
        self._frames.put_nowait((current, prefix))
        return current

    def _capture(self) -> None:
        proc = self._recorder
        recent: deque[bytes] = deque(maxlen=10)
        active = above = silence = duration = 0
        try:
            while not self._closed.is_set():
                frame = proc.stdout.read(_FRAME_BYTES)
                if self._closed.is_set() or not self._is_active():
                    return
                if len(frame) != _FRAME_BYTES:
                    break
                samples = array.array("h", frame)
                if sys.byteorder != "little":
                    samples.byteswap()
                rms = self.voice._rms(samples)
                if not active:
                    recent.append(frame)
                    # Reject short clicks and low-level speaker leakage. Keep
                    # listening during output, including the first spoken word.
                    level = self._threshold * (1.35 if self._player is not None else 1)
                    above = above + 1 if rms >= level else 0
                    if above >= 3:
                        active = self._begin(b"".join(recent))
                        recent.clear()
                        silence = duration = above = 0
                    continue
                duration += _FRAME_MS
                silence = silence + _FRAME_MS if rms < self._threshold * 0.55 else 0
                if duration <= self._limit:
                    self._frames.put_nowait((active, frame))
                elif duration == self._limit + _FRAME_MS:
                    # Never submit a truncated command. Wait out the utterance.
                    self._reject(active, "单次说话时间过长，已放弃本次识别")
                if silence >= self._silence:
                    self._frames.put_nowait((active, None))
                    active = 0
        except (OSError, ValueError, queue.Full):
            # Unexpected EOF and stream errors follow the same shutdown path.
            return
        finally:
            proc.stdout.close()
            if not self._closed.is_set():
                self.close()
                if self._is_active():
                    try:
                        self.on_error("麦克风连接已断开，实时录音已停止")
                    finally:
                        if self.on_closed is not None:
                            self.on_closed()

    def _reject(self, number: int, message: str) -> None:
        with self._delivery:
            if self._current(number):
                self._speech_id += 1
                self.on_error(message)
                self.on_final("")

    def _recognize(self) -> None:
        decoder = None
        current = 0
        pcm = bytearray()
        partial = ""
        try:
            while not self._closed.is_set():
                try:
                    number, data = self._frames.get(timeout=0.1)
                except queue.Empty:
                    continue
                if not self._current(number):
                    continue
                try:
                    if number != current:
                        if decoder:
                            decoder.close()
                            decoder = None
                        current, partial = number, ""
                        pcm.clear()
                        if not self._cloud:
                            decoder = _Vosk(self._lib, self._model)
                    if data is not None:
                        if decoder:
                            text = decoder.accept(data)
                            if text and text != partial:
                                with self._delivery:
                                    if self._current(number):
                                        partial = text
                                        self.on_partial(text)
                        else:
                            pcm.extend(data)
                        continue
                    if decoder:
                        final = decoder.finish()
                        decoder.close()
                        decoder = None
                    else:
                        final = self.voice._deepseek_asr(self.config, self.voice._pcm_to_wav(bytes(pcm)))
                        pcm.clear()
                    with self._delivery:
                        if self._current(number):
                            heard = self.voice.normalize(final)
                            repeated = len(heard) >= 4 and heard == self._echo_reference
                            self.on_final("" if repeated else final.strip())
                except Exception:
                    self._reject(number, "语音识别失败，请重试")
        finally:
            if decoder:
                decoder.close()

    def _current(self, number: int) -> bool:
        return not self._closed.is_set() and self._is_active() and number == self._speech_id

    def interrupt(self) -> None:
        """Revoke pending synthesis and stop this session's player immediately."""
        with self._lock:
            self._output_id += 1
            if self._player is not None and self._player.poll() is None:
                self._player.kill()

    def speak(self, text: str, cancelled: threading.Event) -> None:
        """Play a sentence on the output worker without blocking speech detection."""
        if self.options.get("enabled") is False:
            raise RuntimeError("语音功能未启用")
        number = self._output_id

        def stale() -> bool:
            return self._closed.is_set() or cancelled.is_set() or number != self._output_id

        if stale() or not text.strip():
            return
        player = shutil.which("paplay") or self.voice._audio_player()
        if not player:
            raise RuntimeError("请安装音频播放器 paplay、pw-play 或 aplay")
        if not self._render_slots.acquire(blocking=False):
            raise RuntimeError("语音合成忙，请稍后重试")
        # An in-flight provider call may not support cancellation. Release the
        # output worker on interruption and bound the number of late renderers.
        ready = threading.Event()
        result = {}

        def render() -> None:
            try:
                if not stale():
                    result.update(self.voice.tts_speak(self.config, text))
            except Exception:
                result["ok"] = False
            finally:
                self._render_slots.release()
                ready.set()

        try:
            threading.Thread(target=render, name="clavis-tts", daemon=True).start()
        except RuntimeError:
            self._render_slots.release()
            raise
        deadline = time.monotonic() + _RENDER_TIMEOUT
        while not ready.wait(0.02):
            if stale():
                return
            if time.monotonic() >= deadline:
                raise RuntimeError("实时语音合成超时")
        with self._lock:
            if stale():
                return
            if not result.get("ok"):
                raise RuntimeError("实时语音合成失败")
            path = Path(result["output"]["path"]).resolve()
            if not path.is_relative_to(self.voice.voice_dir.resolve()):
                raise RuntimeError("无效的语音合成结果")
            cmd = [player]
            if Path(player).name == "paplay":
                cmd.append(_ECHO_FILTER)
            proc = self._popen([*cmd, str(path)], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               env=self.voice._graphical_env())
            self._player = proc
            self._last_text = self.voice.normalize(text)
        try:
            deadline = time.monotonic() + _PLAYBACK_TIMEOUT
            while proc.poll() is None:
                if stale() or time.monotonic() > deadline:
                    proc.kill()
                    break
                cancelled.wait(0.02)
            if proc.wait(timeout=2) != 0 and not stale():
                raise RuntimeError("实时语音播放失败")
        finally:
            with self._lock:
                self._last_end = time.monotonic()
                self._player = None

    def close(self) -> None:
        with self._lock:
            if self._closed.is_set():
                return
            self._closed.set()
            self.interrupt()
            recorder = self._recorder
        if recorder is not None:
            if recorder.poll() is None:
                recorder.kill()
            recorder.wait(timeout=2)
        for worker in self._workers:
            if worker is not threading.current_thread():
                worker.join(timeout=0.3)
