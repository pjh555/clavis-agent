"""L6 - Perception Runtime.

Perception providers translate hardware/terminal signals into AIP
``InputEvent`` values.  Providers never execute actions and never call a model.
The fusion stage groups events that belong to the same user turn and produces
one ``Observation`` for the intent runtime.
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Protocol

from .protocol import (
    CoordinateSpace, GazePayload, GesturePayload, InputEvent, KeyboardPayload,
    Modality, ObjectReference, PointerPayload, TouchPayload, VoicePayload,
    merge_events, new_id,
)


class PerceptionProvider(Protocol):
    def id(self) -> str: ...
    def modalities(self) -> list[Modality]: ...
    def start(self) -> bool: ...
    def stop(self) -> None: ...
    def set_event_callback(self, callback: Callable[[InputEvent], None]) -> None: ...


class BaseProvider:
    def __init__(self, provider_id: str, modalities: Iterable[Modality]):
        self._id = provider_id
        self._modalities = list(modalities)
        self._callback: Callable[[InputEvent], None] | None = None
        self._active = False

    def id(self) -> str:
        return self._id

    def modalities(self) -> list[Modality]:
        return list(self._modalities)

    def start(self) -> bool:
        self._active = True
        return True

    def stop(self) -> None:
        self._active = False

    def set_event_callback(self, callback: Callable[[InputEvent], None]) -> None:
        self._callback = callback

    def emit(self, event: InputEvent) -> None:
        if self._callback:
            self._callback(event)


@dataclass
class Observation:
    """Fused perception result for one interaction turn."""

    observation_id: str = field(default_factory=lambda: new_id("obs"))
    events: list[InputEvent] = field(default_factory=list)
    modalities: list[Modality] = field(default_factory=list)
    text: str = ""
    confidence: float = 0.0
    primary: InputEvent | None = None
    references: list[ObjectReference] = field(default_factory=list)
    started_ns: int = field(default_factory=time.monotonic_ns)
    ended_ns: int = field(default_factory=time.monotonic_ns)
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "observation_id": self.observation_id,
            "modalities": [m.value for m in self.modalities],
            "text": self.text,
            "confidence": self.confidence,
            "events": [e.to_dict() for e in self.events],
            "references": [r.to_dict() for r in self.references],
            "started_ns": self.started_ns,
            "ended_ns": self.ended_ns,
            "meta": self.meta,
        }


class TextPerception(BaseProvider):
    """Chat box / programmatic text input as a perception source."""

    def __init__(self):
        super().__init__("perception.text", [Modality.KEYBOARD, Modality.VOICE])

    def ingest(self, text: str, *, session_id: str, device_id: str, modality: Modality = Modality.KEYBOARD,
               attachments: list[dict] | None = None) -> InputEvent:
        payload = (VoicePayload(transcript=text, is_final=True) if modality is Modality.VOICE
                   else KeyboardPayload(text=text))
        event = InputEvent(
            session_id=session_id, device_id=device_id, modality=modality,
            coordinate_space=CoordinateSpace.UNSPECIFIED, payload=payload,
            source="terminal.chat", meta={"attachments": attachments or []},
        )
        self.emit(event)
        return event


class VoicePerception(BaseProvider):
    """Wraps a speech-to-text function (local Vosk or DeepSeek ASR)."""

    def __init__(self, transcribe: Callable[[str], dict] | None = None):
        super().__init__("perception.voice", [Modality.VOICE])
        self._transcribe = transcribe

    def ingest_audio(self, path: str, *, session_id: str, device_id: str) -> InputEvent:
        result = {}
        if self._transcribe:
            try:
                result = self._transcribe(path) or {}
            except Exception as error:  # keep perception failure local
                result = {"ok": False, "error": str(error)}
        text = str(result.get("text") or result.get("output", {}).get("text") or "")
        event = InputEvent(
            session_id=session_id, device_id=device_id, modality=Modality.VOICE,
            coordinate_space=CoordinateSpace.UNSPECIFIED,
            payload=VoicePayload(transcript=text, is_final=True, audio_path=path,
                                 duration_ms=int(result.get("duration_ms") or 0)),
            confidence=1.0 if text else 0.0, source="perception.voice",
            meta={"stt": result},
        )
        self.emit(event)
        return event


class PointerPerception(BaseProvider):
    def __init__(self):
        super().__init__("perception.pointer", [Modality.POINTER, Modality.TOUCH, Modality.GESTURE])

    def ingest_point(self, x: float, y: float, *, session_id: str, device_id: str,
                     space: CoordinateSpace = CoordinateSpace.DESKTOP_LOGICAL,
                     kind: Modality = Modality.POINTER, gesture: str = "click") -> InputEvent:
        if kind is Modality.TOUCH:
            payload = TouchPayload(x=x, y=y, space=space, gesture=gesture)
        elif kind is Modality.GESTURE:
            payload = GesturePayload(gesture_type=gesture, x=x, y=y, space=space)
        else:
            payload = PointerPayload(x=x, y=y, space=space)
        event = InputEvent(session_id=session_id, device_id=device_id, modality=kind,
                           coordinate_space=space, payload=payload, source="perception.pointer")
        self.emit(event)
        return event


class GazePerception(BaseProvider):
    def __init__(self):
        super().__init__("perception.gaze", [Modality.GAZE, Modality.HEAD_POSE])

    def ingest_gaze(self, x: float, y: float, *, session_id: str, device_id: str,
                    dwell_ms: int = 0, space: CoordinateSpace = CoordinateSpace.GAZE_RAY) -> InputEvent:
        event = InputEvent(
            session_id=session_id, device_id=device_id, modality=Modality.GAZE,
            coordinate_space=space, payload=GazePayload(x=x, y=y, space=space, dwell_ms=dwell_ms),
            source="perception.gaze",
        )
        self.emit(event)
        return event


class EnvironmentPerception(BaseProvider):
    """Periodic environment snapshot from the platform layer."""

    def __init__(self, snapshot: Callable[[], dict] | None = None):
        super().__init__("perception.environment", [Modality.SYSTEM])
        self._snapshot = snapshot
        self._last: dict = {}

    def sample(self) -> dict:
        if not self._snapshot:
            return dict(self._last)
        try:
            self._last = dict(self._snapshot() or {})
        except Exception:
            pass
        return dict(self._last)


class PerceptionRuntime:
    """Registry + fusion for all providers."""

    def __init__(self):
        self._providers: dict[str, BaseProvider] = {}
        self._events: list[InputEvent] = []
        self._lock = threading.RLock()

    def register(self, provider: BaseProvider) -> None:
        self._providers[provider.id()] = provider
        provider.set_event_callback(self._on_event)

    def provider(self, provider_id: str) -> BaseProvider | None:
        return self._providers.get(provider_id)

    def _on_event(self, event: InputEvent) -> None:
        with self._lock:
            self._events.append(event)
            if len(self._events) > 512:
                del self._events[:-256]

    def ingest(self, event: InputEvent) -> InputEvent:
        self._on_event(event)
        return event

    def recent(self, limit: int = 32) -> list[InputEvent]:
        with self._lock:
            return list(self._events[-limit:])

    def start_all(self) -> dict[str, bool]:
        return {pid: provider.start() for pid, provider in self._providers.items()}

    def stop_all(self) -> None:
        for provider in self._providers.values():
            provider.stop()

    def fuse(self, events: Iterable[InputEvent] | None = None, *,
             window_ms: int = 1500) -> Observation:
        events = merge_events(events if events is not None else self.recent())
        if not events:
            return Observation()
        latest = max(event.monotonic_ns for event in events)
        window_ns = max(1, window_ms) * 1_000_000
        group = [e for e in events if latest - e.monotonic_ns <= window_ns]
        group.sort(key=lambda e: e.monotonic_ns)
        modalities: list[Modality] = []
        for event in group:
            if event.modality not in modalities:
                modalities.append(event.modality)
        texts = []
        for event in group:
            payload = event.payload
            text = getattr(payload, "transcript", "") or getattr(payload, "text", "")
            if text:
                texts.append(str(text))
        confidence = max((e.confidence for e in group), default=0.0)
        primary = next((e for e in reversed(group) if e.modality in (Modality.VOICE, Modality.KEYBOARD)),
                       group[-1])
        return Observation(
            events=group, modalities=modalities, text=" ".join(texts).strip(),
            confidence=confidence, primary=primary,
            started_ns=group[0].monotonic_ns, ended_ns=group[-1].monotonic_ns,
            meta={"provider_count": len(self._providers)},
        )


# ---------------------------------------------------------------------------
# Language-agnostic reference extraction (used by intent + memory)
# ---------------------------------------------------------------------------

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
FILE_RE = re.compile(r"(?:~|/)[^\s，。；;\"']+")
QUOTED_RE = re.compile(r"[「“\"]([^」”\"]{1,64})[」”\"]")


def extract_references(text: str) -> list[ObjectReference]:
    refs: list[ObjectReference] = []
    for match in URL_RE.finditer(text or ""):
        url = match.group(0).rstrip(".,);]")
        refs.append(ObjectReference(kind="url", label=url, uri=url, attributes={"source": "text"}))
    for match in FILE_RE.finditer(text or ""):
        path = match.group(0).rstrip(".,);]")
        if len(path) > 1:
            refs.append(ObjectReference(kind="file", label=path, uri=path,
                                        attributes={"source": "text"}))
    for match in QUOTED_RE.finditer(text or ""):
        refs.append(ObjectReference(kind="mention", label=match.group(1),
                                    attributes={"source": "text"}))
    return refs
