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
    """Independent ingress, two bounded inference workers and one playback lane.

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
        self._pending: Turn | None = None
        self._play = deque()
        self._want_audio = False
        self._audio = None
        self._mic_epoch = 0
        self._utterance = False
        self._threads = []
        self.events.emit("session.ready", {"version": 1, "audio": False, "watching": False})
        for name, job in (("model-a", self._infer), ("model-b", self._infer),
                          ("play", self._playback), ("devices", self._devices)):
            thread = threading.Thread(target=job, name="clavis-rt-" + name, daemon=True)
            self._threads.append(thread)
            thread.start()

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
            self._pending = None
            self._play.clear()
            if self._audio:
                self._audio.interrupt()
            self.events.emit("turn.cancelled", {"reason": reason}, turn.id)
            self._cv.notify_all()

    def _submit(self, text: str, *, voice: bool) -> None:
        if not isinstance(text, str) or not 0 < len(text.strip()) <= 8192 or "\0" in text:
            self._error("invalid_text", "请输入 1 到 8192 个字符")
            return
        stop = stop_phrase(text)
        self._cancel("stop" if stop else "superseded")
        if stop:
            self.events.emit("stopped", {})
            return
        turn = Turn(uuid.uuid4().hex, self.id, text.strip(), voice)
        self._turn = self._pending = turn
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
                self.events.emit("stopped", {})
            elif kind == "ping":
                self.events.emit("pong", {})
            elif kind == "audio.start":
                if self._want_audio:
                    self.events.emit("audio.started" if self._audio else "audio.starting", {})
                else:
                    self._want_audio = True
                    self._cv.notify_all()
            elif kind == "audio.stop":
                if not self._want_audio and not self._audio:
                    self.events.emit("audio.stopped", {})
                    return
                self._cancel("audio.stop")
                self._want_audio = False
                self._mic_epoch += 1
                self._cv.notify_all()
                self.events.emit("audio.stopping", {})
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

    def _heard(self, epoch: int, kind: str, text: str = "") -> None:
        with self._cv:
            if self._closed or epoch != self._mic_epoch or not self._want_audio:
                return
            if kind == "closed":
                self._want_audio = False
                self._cancel("microphone_lost")
                self._cv.notify_all()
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

    def _devices(self) -> None:
        # Opening a local recognizer may load a large model. Keep command
        # reception, desktop updates and the stop command responsive meanwhile.
        while True:
            with self._cv:
                self._cv.wait_for(lambda: self._want_audio or self._closed)
                if self._closed:
                    return
                self._mic_epoch += 1
                epoch = self._mic_epoch
            candidate = None
            try:
                candidate = self._audio_factory(
                    is_active=lambda n=epoch: not self._closed and self._want_audio and n == self._mic_epoch,
                    on_closed=lambda n=epoch: self._heard(n, "closed"),
                    on_start=lambda n=epoch: self._heard(n, "start"),
                    on_partial=lambda text, n=epoch: self._heard(n, "partial", text),
                    on_final=lambda text, n=epoch: self._heard(n, "final", text),
                    on_error=lambda text, n=epoch: self._heard(n, "error", text))
                candidate.start()
                with self._cv:
                    if not self._closed and self._want_audio and self._mic_epoch == epoch:
                        self._audio = candidate
                        self.events.emit("audio.started", {})
                        self._cv.wait_for(lambda: self._closed or not self._want_audio
                                          or self._mic_epoch != epoch)
                        self._audio = None
            except Exception as exc:
                with self._cv:
                    if epoch == self._mic_epoch:
                        self._want_audio = False
                        self._error("audio_unavailable", str(exc)[:200] if isinstance(exc, RuntimeError)
                                    else "无法启动语音会话")
            finally:
                if candidate:
                    try:
                        candidate.close()
                    except Exception:
                        self._error("audio_close", "音频设备未正常关闭")
                self.events.emit("audio.stopped", {})

    def _say(self, turn: Turn, phrases: list[str]) -> None:
        if not self._auto_speak or not self._audio or not self._want_audio:
            return
        for phrase in phrases:
            if len(self._play) >= 32:
                self.events.emit("speech.truncated", {}, turn.id)
                break
            self._play.append((turn, phrase))
        self._cv.notify_all()

    def _stream(self, turn: Turn, sentences: Sentences, event: dict) -> None:
        with self._cv:
            if turn is not self._turn or turn.cancelled.is_set():
                return
            kind = event.get("type")
            if kind == "delta":
                delta = str(event.get("text") or "")
                if delta:
                    self.events.emit("response.delta", {"text": delta}, turn.id)
                    self._say(turn, sentences.feed(delta))
            elif kind in ("tool_start", "tool_result"):
                name = str(event.get("name") or "")
                info = {"name": name, "id": str(event.get("id") or event.get("node_id") or "")}
                if kind == "tool_result":
                    info["ok"] = event.get("ok") is True
                elif self._narrate:
                    phrase = {"desktop_ui_tree": "正在查看控件。", "list_windows": "正在查看窗口。",
                              "desktop_ui_action": "正在检查操作权限。", "open_app": "正在启动应用。"}
                    if name in phrase:
                        self._say(turn, [phrase[name]])
                self.events.emit(kind.replace("_", "."), info, turn.id)

    def _infer(self) -> None:
        while True:
            with self._cv:
                self._cv.wait_for(lambda: self._closed or
                                  (not self._revoking and (self._pending or self._revoke)))
                # Revoke pending approvals before admitting another command.
                # Never call SQLite on the microphone or socket thread.
                if self._revoke:
                    self._revoking = True
                    revoke = self._revoke.pop()
                elif self._closed:
                    return
                else:
                    revoke = None
                    turn, self._pending = self._pending, None
            if revoke:
                try:
                    ok = bool(self._cancel_task and self._cancel_task(revoke))
                except Exception:
                    ok = False
                with self._cv:
                    self._revoking = False
                    self.events.emit("approval.revoked", {"task_id": revoke, "ok": ok})
                    self._cv.notify_all()
                continue
            sentences = Sentences()
            try:
                result = self._brain(turn, lambda event, t=turn, s=sentences: self._stream(t, s, event),
                                     self._watch.context)
                reply = str(result.get("text") or "")
                status = str(result.get("status") or "")
                task_id = str(result.get("task_id") or "")
            except Exception:
                with self._cv:
                    if turn is self._turn:
                        self._cancel("inference_error")
                        self._error("inference_error", "本轮推理失败，请检查模型和代理配置")
                continue
            with self._cv:
                if task_id and self._cancel_task:
                    if status == "waiting_confirmation":
                        if turn is self._turn and not turn.cancelled.is_set():
                            self._approvals.add(task_id)
                        else:
                            self._revoke.add(task_id)
                            self._cv.notify_all()
                    else:
                        self._approvals.discard(task_id)
                if turn is not self._turn:
                    continue
                if turn.cancelled.is_set():
                    self._cancel("cancelled")
                    continue
                self.events.emit("response.done", {"text": reply, "status": status,
                                                    "task_id": task_id}, turn.id)
                self._say(turn, sentences.finish(reply))
                self._play.append((turn, None))
                self._cv.notify_all()

    def _playback(self) -> None:
        while True:
            with self._cv:
                self._cv.wait_for(lambda: self._closed or self._play)
                if self._closed:
                    return
                turn, phrase = self._play.popleft()
                if turn is not self._turn:
                    continue
                if phrase is None:
                    self._turn = None
                    self.events.emit("turn.done", {}, turn.id)
                    continue
                audio = self._audio
                if not audio or turn.cancelled.is_set():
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
            self._want_audio = False
            self._cancel("disconnect")
            self._cv.notify_all()
        self.events.close()
        self._watch.close()
        deadline = time.monotonic() + timeout
        for worker in self._threads:
            if worker is not threading.current_thread():
                worker.join(max(0.0, deadline - time.monotonic()))
        return not any(worker.is_alive() for worker in self._threads)
