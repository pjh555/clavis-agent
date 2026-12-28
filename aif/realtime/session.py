"""A connection owns its microphone, observation subscription and cancellable turns."""
from __future__ import annotations

import re
import threading
import time
import uuid
from collections import deque
from typing import Callable

from .brain import Sentences, Turn
from .events import Events

_STOP = re.compile(r"(?:停|停下|停止|暂停|别说了|别操作了|取消|算了|结束|stop|cancel|pause)(?:一下|吧)?", re.I)


def stop_phrase(text: str) -> bool:
    # Vosk can insert spaces between individual Chinese words.
    return bool(_STOP.fullmatch("".join(text.split()).strip("。！？，,.!?")))


class RealtimeSession:
    """Start workers only when a turn or microphone actually needs them.

    A stopped provider can take time to return. The spare worker admits the
    replacement turn while the previous request drains. Pending turns coalesce.
    """
    def __init__(self, brain: Callable, *, audio_factory: Callable,
                 watch_factory: Callable, narrate: bool = False, auto_speak: bool = True,
                 cancel_task: Callable[[str], bool] | None = None):
        self.id = "rt_" + uuid.uuid4().hex
        self.events = Events(self.id)
        self._brain = brain
        self._audio_factory = audio_factory
        self._watch = watch_factory(self.events.emit)
        self._narrate = narrate
        self._auto_speak = auto_speak
        self._cancel_task = cancel_task
        self._approvals: set[str] = set()
        self._revoke: set[str] = set()
        self._revoking = False
        self._cv = threading.Condition()
        self._closed = False
        self._turn: Turn | None = None
        self._pending = False
        self._play = deque()
        self._mic: object | None = None
        self._audio = None
        self._utterance = False
        self._workers: dict[str, threading.Thread] = {}
        self.events.emit("session.ready", {"version": 1, "audio": False, "watching": False})

    def _worker(self, name: str, job: Callable) -> None:
        # Caller holds the condition so concurrent commands cannot start duplicates.
        if name not in self._workers:
            thread = threading.Thread(target=job, name="clavis-rt-" + name, daemon=True)
            thread.start()
            self._workers[name] = thread

    def recv(self, timeout: float = 0.2) -> dict | None:
        return self.events.recv(timeout)

    def _error(self, code: str, message: str) -> None:
        self.events.emit("error", {"code": code, "message": message})

    def _cancel(self, reason: str) -> None:
        """Caller owns the condition. Never wait for a model, subprocess or I/O."""
        self._utterance = False
        if reason in ("stop", "disconnect", "audio.stop") and self._approvals:
            self._revoke.update(self._approvals)
            self._approvals.clear()
            self._cv.notify_all()
        if self._turn:
            turn, self._turn = self._turn, None
            turn.cancelled.set()
            # A provider that took the turn may ignore cancellation until timeout.
            if not self._closed and not self._pending:
                self._worker("spare", self._infer)
            self._pending = False
            self._play.clear()
            if self._audio:
                self._audio.interrupt()
            self.events.emit("turn.cancelled", {"reason": reason}, turn.id)
        if reason == "stop":
            self.events.emit("stopped", {})

    def _submit(self, text: str, *, voice: bool) -> None:
        if not isinstance(text, str) or not 0 < len(text.strip()) <= 8192 or "\0" in text:
            self._error("invalid_text", "请输入 1 到 8192 个字符")
            return
        if stop_phrase(text):
            self._cancel("stop")
            return
        self._cancel("superseded")
        self._worker("model", self._infer)
        self._turn = turn = Turn(uuid.uuid4().hex, self.id, text.strip(), voice)
        self._pending = True
        self.events.emit("turn.started", {"source": "voice" if voice else "text"}, turn.id)
        self._cv.notify_all()

    def handle(self, message: dict) -> None:
        kind = message.get("type") if isinstance(message, dict) else None
        with self._cv:
            if self._closed:
                return
            if kind == "text":
                self._submit(message.get("text"), voice=False)
            elif kind == "stop":
                self._cancel("stop")
            elif kind == "ping":
                self.events.emit("pong", {})
            elif kind == "audio.start":
                if self._mic is not None:
                    self.events.emit("audio.started" if self._audio else "audio.starting", {})
                else:
                    self._mic = mic = object()
                    self._worker("audio", lambda: self._devices(mic))
            elif kind == "audio.stop":
                if self._mic is not None:
                    self._stop_audio("audio.stop")
                self.events.emit("audio.stopping" if "audio" in self._workers else "audio.stopped", {})
            elif kind not in ("watch", "unwatch"):
                self._error("invalid_command", "不支持的实时命令")
        if kind == "watch":
            try:
                self._watch.start(
                    backend=message.get("backend", "windows"), target=message.get("target", ""),
                    interval_ms=message.get("interval_ms", 500), max_nodes=message.get("max_nodes", 300),
                    screen=message.get("screen", False))
            except (ValueError, TypeError, PermissionError, RuntimeError) as exc:
                self._error("watch_rejected", str(exc)[:200])
        elif kind == "unwatch":
            self._watch.stop()
            self.events.emit("watch.stopped", {})

    def _stop_audio(self, reason: str) -> None:
        self._cancel(reason)
        self._mic = self._audio = None
        self._cv.notify_all()

    def _heard(self, mic: object, kind: str, text: str = "") -> None:
        with self._cv:
            if mic is not self._mic:
                return
            if kind == "closed":
                self._stop_audio("microphone_lost")
            elif kind == "error":
                self._utterance = False
                self._error("microphone", text[:200])
            elif kind == "start":
                self._cancel("barge_in")
                self._utterance = True
                self.events.emit("speech.started", {})
            elif self._utterance:
                self.events.emit("speech." + kind, {"text": text})
                if kind == "final":
                    self._utterance = False
                    if text.strip():
                        self._submit(text, voice=True)

    def _devices(self, mic: object) -> None:
        # Capture and recognition continue inside the device during playback.
        while True:
            if mic is self._mic:
                self._run_audio(mic)
            with self._cv:
                self.events.emit("audio.stopped", {})
                mic = self._mic  # A restart can arrive during open or close.
                if mic is None:
                    del self._workers["audio"]
                    return

    def _run_audio(self, mic: object) -> None:
        audio = None
        try:
            audio = self._audio_factory(
                is_active=lambda: mic is self._mic,
                on_closed=lambda: self._heard(mic, "closed"),
                on_start=lambda: self._heard(mic, "start"),
                on_partial=lambda text: self._heard(mic, "partial", text),
                on_final=lambda text: self._heard(mic, "final", text),
                on_error=lambda text: self._heard(mic, "error", text))
            audio.start()
            with self._cv:
                if mic is not self._mic:
                    return
                self._audio = audio
                self.events.emit("audio.started", {})
            self._playback(mic, audio)
        except Exception as exc:
            with self._cv:
                if mic is self._mic:
                    self._mic = self._audio = None
                    self._error("audio_unavailable", str(exc)[:200] if isinstance(exc, RuntimeError)
                                else "无法启动语音会话")
        finally:
            if audio is not None:
                try:
                    audio.close()
                except Exception:
                    self._error("audio_close", "音频设备未正常关闭")

    def _say(self, turn: Turn, phrases: list[str]) -> None:
        for phrase in phrases:
            if len(self._play) >= 32:
                self.events.emit("speech.truncated", {}, turn.id)
                break
            self._play.append((turn, phrase))
        if phrases:
            self._cv.notify_all()

    def _tool_event(self, turn: Turn, event: dict) -> None:
        kind = event["type"]
        name = str(event.get("name") or "")
        info = {"name": name, "id": str(event.get("id") or event.get("node_id") or "")}
        if kind == "tool_result":
            info["ok"] = event.get("ok") is True
        elif self._narrate and self._auto_speak and self._audio:
            phrase = {"desktop_ui_tree": "正在查看控件。", "list_windows": "正在查看窗口。",
                      "desktop_ui_action": "正在检查操作权限。", "open_app": "正在启动应用。"}
            if name in phrase:
                self._say(turn, [phrase[name]])
        self.events.emit(kind.replace("_", "."), info, turn.id)

    def _infer(self) -> None:
        while True:
            with self._cv:
                self._cv.wait_for(lambda: not self._revoking and
                                  (self._closed or self._pending or self._revoke))
                # Revoke pending approvals before admitting another command.
                # Never call SQLite on the microphone or socket thread.
                if self._revoke:
                    self._revoking = True
                    revoke = self._revoke.pop()
                elif self._closed:
                    return
                else:
                    revoke = None
                    turn, self._pending = self._turn, False
            if revoke:
                try:
                    ok = bool(self._cancel_task and self._cancel_task(revoke))
                except Exception:
                    ok = False
                with self._cv:
                    self._revoking = False
                    self.events.emit("approval.revoked", {"task_id": revoke, "ok": ok})
                    self._cv.notify_all()
            else:
                self._run_turn(turn)

    def _run_turn(self, turn: Turn) -> None:
        # Audio can become ready mid-answer. Count the silent prefix without
        # buffering or splitting text that the user never asked to hear.
        silent_chars = 0
        sentences = None
        finished = False

        def stream(event: dict) -> None:
            nonlocal silent_chars, sentences
            with self._cv:
                if finished or turn is not self._turn or turn.cancelled.is_set():
                    return
                kind = event.get("type")
                if kind in ("tool_start", "tool_result"):
                    self._tool_event(turn, event)
                elif kind == "delta" and (delta := str(event.get("text") or "")):
                    self.events.emit("response.delta", {"text": delta}, turn.id)
                    if self._auto_speak and self._audio:
                        sentences = sentences or Sentences()
                        self._say(turn, sentences.feed(delta))
                    else:
                        silent_chars += len(delta)

        try:
            result = self._brain(turn, stream, self._watch.context)
            reply = str(result.get("text") or "")
            status = str(result.get("status") or "")
            task_id = str(result.get("task_id") or "")
        except Exception:
            with self._cv:
                if turn is self._turn:
                    self._cancel("inference_error")
                    self._error("inference_error", "本轮推理失败，请检查模型和代理配置")
            return
        with self._cv:
            finished = True
            if task_id and self._cancel_task:
                if status != "waiting_confirmation":
                    self._approvals.discard(task_id)
                elif turn is self._turn and not turn.cancelled.is_set():
                    self._approvals.add(task_id)
                else:
                    self._revoke.add(task_id)
                    self._cv.notify_all()
            if turn is not self._turn:
                return
            if turn.cancelled.is_set():
                self._cancel("cancelled")
                return
            self.events.emit("response.done", {"text": reply, "status": status,
                                                "task_id": task_id}, turn.id)
            if self._auto_speak and self._audio:
                self._say(turn, (sentences or Sentences()).finish(reply[silent_chars:]))
                self._play.append((turn, None))
                self._cv.notify_all()
            else:
                self._done(turn)

    def _done(self, turn: Turn) -> None:
        self._turn = None
        self.events.emit("turn.done", {}, turn.id)

    def _playback(self, mic: object, audio) -> None:
        while True:
            with self._cv:
                self._cv.wait_for(lambda: mic is not self._mic or self._play)
                if mic is not self._mic:
                    return
                turn, phrase = self._play.popleft()
                if turn is not self._turn:
                    continue
                if phrase is None:
                    self._done(turn)
                    continue
                if turn.cancelled.is_set():
                    continue
                self.events.emit("playback.started", {}, turn.id)
            try:
                audio.speak(phrase, turn.cancelled)
            except Exception:
                with self._cv:
                    if turn is self._turn:
                        self._error("synthesis_error", "语音播放失败，文字输出仍可用")
            finally:
                with self._cv:
                    if turn is self._turn:
                        self.events.emit("playback.finished", {}, turn.id)

    def close(self, timeout: float = 3.0) -> bool:
        with self._cv:
            self._closed = True
            self._stop_audio("disconnect")
            workers = tuple(self._workers.values())
        self.events.close()
        self._watch.close()
        deadline = time.monotonic() + timeout
        for worker in workers:
            if worker is not threading.current_thread():
                worker.join(max(0.0, deadline - time.monotonic()))
        return not any(worker.is_alive() for worker in workers)
