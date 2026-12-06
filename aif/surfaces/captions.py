"""L3.5 surface: live captions.

A caption session is a long-running, append-only transcript.  The runtime owns
segmentation (it delegates to the existing voice/VAD pipeline), while the shell
only polls the current state.  Translation is optional and applied per final
segment so the overlay can show source and target side by side.
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Callable


@dataclass
class CaptionSegment:
    id: str
    text: str
    translation: str = ""
    engine: str = ""
    source: str = ""
    started_at: float = field(default_factory=time.time)
    ended_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return asdict(self)


class LiveCaptionService:
    """Continuously transcribe audio into caption segments.

    ``transcribe(source, translate_to)`` must block until one utterance is
    available (or return ``{"ok": False, "silent": True}`` on a timeout).
    ``translate(text, target)`` is optional; without it only the source text is
    shown.  ``stop_callback`` is used to interrupt a blocking capture.
    """

    def __init__(self, *, transcribe: Callable[[str, str], dict],
                 translate: Callable[[str, str], str] | None = None,
                 stop_callback: Callable[[], None] | None = None,
                 max_segments: int = 80):
        self.transcribe = transcribe
        self.translate = translate
        self.stop_callback = stop_callback
        self.max_segments = max(8, int(max_segments))
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._generation = 0
        self._segments: list[CaptionSegment] = []
        self._active = False
        self._source = "system"
        self._translate_to = ""
        self._partial = ""
        self._error = ""
        self._engine = ""
        self._revision = 0
        self._started_at = 0.0

    # ------------------------------------------------------------------
    # Control
    # ------------------------------------------------------------------
    def start(self, *, source: str = "system", translate_to: str = "") -> dict:
        with self._lock:
            if self._active:
                self._translate_to = str(translate_to or "")
                return {"ok": True, "already": True, **self.state()}
            self._generation += 1
            generation = self._generation
            self._stop = threading.Event()
            self._active = True
            self._source = str(source or "system")
            self._translate_to = str(translate_to or "")
            self._partial = ""
            self._error = ""
            self._engine = ""
            self._started_at = time.time()
            self._thread = threading.Thread(target=self._loop, args=(generation,),
                                            name="clavis-captions", daemon=True)
            self._thread.start()
        return {"ok": True, **self.state()}

    def stop(self) -> dict:
        with self._lock:
            self._active = False
            self._stop.set()
            callback = self.stop_callback
        if callback is not None:
            try:
                callback()
            except Exception:
                pass
        return {"ok": True, **self.state()}

    def clear(self) -> dict:
        with self._lock:
            self._segments = []
            self._partial = ""
            self._revision += 1
        return {"ok": True, **self.state()}

    def state(self) -> dict:
        with self._lock:
            return {
                "ok": True,
                "active": self._active,
                "source": self._source,
                "translate_to": self._translate_to,
                "partial": self._partial,
                "error": self._error,
                "engine": self._engine,
                "started_at": self._started_at,
                "revision": self._revision,
                "segments": [segment.to_dict() for segment in self._segments[-24:]],
            }

    # ------------------------------------------------------------------
    # Worker
    # ------------------------------------------------------------------
    def _loop(self, generation: int) -> None:
        idle_sleep = 0.15
        while not self._stop.is_set():
            with self._lock:
                if generation != self._generation or not self._active:
                    return
                source = self._source
                target = self._translate_to
            try:
                result = self.transcribe(source, target) or {}
            except Exception as error:  # pragma: no cover - defensive
                result = {"ok": False, "error": str(error)}
            if self._stop.is_set() or generation != self._generation:
                return
            if not result.get("ok"):
                message = str(result.get("error") or "")
                silent = bool(result.get("silent")) or "没有检测到说话" in message \
                    or "没有检测到语音" in message
                with self._lock:
                    if not silent:
                        self._error = message[:300]
                    self._partial = str(result.get("partial") or "")
                    if not silent:
                        self._revision += 1
                if silent:
                    time.sleep(idle_sleep)
                continue
            text = str(result.get("text") or "").strip()
            partial = str(result.get("partial") or "").strip()
            with self._lock:
                self._partial = partial
                if text:
                    self._engine = str(result.get("engine") or "")
                    self._error = ""
            if not text:
                time.sleep(idle_sleep)
                continue
            translation = ""
            if target and self.translate is not None:
                try:
                    translation = str(self.translate(text, target) or "")
                except Exception as error:
                    with self._lock:
                        self._error = f"翻译失败：{error}"[:300]
            segment = CaptionSegment(
                id=uuid.uuid4().hex[:10],
                text=text,
                translation=translation,
                engine=str(result.get("engine") or ""),
                source=source,
            )
            with self._lock:
                if generation != self._generation:
                    return
                self._segments.append(segment)
                if len(self._segments) > self.max_segments:
                    self._segments = self._segments[-self.max_segments:]
                self._partial = ""
                self._revision += 1

    def wait(self, timeout: float = 3.0) -> bool:
        """Wait for the worker to exit (primarily for tests/shutdown)."""
        thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()
