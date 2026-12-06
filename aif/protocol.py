"""AIP - Aether Interaction Protocol (aip.v1).

This module is the canonical object model shared by every layer of the
Aether Interaction Framework.  It is deliberately dependency-free so the same
definitions can be mirrored by a C++20 header / Protobuf schema later.

Design rules
------------
* Events are semantic, never device specific.  A touch, a gaze ray and a
  spoken sentence all become ``InputEvent`` values.
* Coordinates always carry a ``CoordinateSpace``.  A bare ``x, y`` is not a
  valid AIP value.
* Every object is immutable-ish data; runtimes add behaviour elsewhere.
* JSON is the debug/interchange format.  Field names are stable and versioned
  by ``AIP_VERSION`` so a Protobuf IDL can be generated from them.
"""
from __future__ import annotations

import dataclasses
import json
import math
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Mapping, Sequence

AIP_VERSION = "aip.v1"


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class Modality(str, Enum):
    UNSPECIFIED = "MODALITY_UNSPECIFIED"
    TOUCH = "TOUCH"
    POINTER = "POINTER"
    KEYBOARD = "KEYBOARD"
    VOICE = "VOICE"
    GESTURE = "GESTURE"
    GAZE = "GAZE"
    HEAD_POSE = "HEAD_POSE"
    SPATIAL = "SPATIAL"
    SYSTEM = "SYSTEM"


class CoordinateSpace(str, Enum):
    """Reference frame of a point, ray, box or pose."""

    UNSPECIFIED = "UNSPECIFIED"
    SCREEN = "SCREEN"                  # physical/logical pixels of one terminal
    DESKTOP_LOGICAL = "DESKTOP_LOGICAL"
    IMAGE_PIXEL = "IMAGE_PIXEL"        # camera frame
    NORMALIZED = "NORMALIZED"          # 0..1, useful for OCR boxes
    GAZE_RAY = "GAZE_RAY"              # origin + direction
    DEVICE = "DEVICE"                  # device-local metric space
    WORLD = "WORLD"                    # shared spatial anchor
    NDC = "NDC"                        # -1..1 graphics clip space


class IntentKind(str, Enum):
    CHAT = "chat"
    OPEN_APP = "open_app"
    APP_TASK = "app_task"
    OPEN_URL = "open_url"
    SEARCH_WEB = "search_web"
    READ_URL = "read_url"
    CREATE_DOCUMENT = "create_document"
    CONTROL_WINDOW = "control_window"
    INPUT_TEXT = "input_text"
    CLIPBOARD = "clipboard"
    AUDIO_CONTROL = "audio_control"
    ANDROID_ACTION = "android_action"
    DELEGATE_AGENT = "delegate_agent"
    SYSTEM_STATUS = "system_status"
    TRANSLATE = "translate"
    TRANSFER = "transfer"
    CONFIRM = "confirm"
    CANCEL = "cancel"
    UNKNOWN = "unknown"


class TaskStatus(str, Enum):
    CREATED = "created"
    PLANNING = "planning"
    WAITING_CONFIRMATION = "waiting_confirmation"
    WAITING_CONTRACT_REVIEW = "waiting_contract_review"
    RUNNING = "running"
    PAUSED = "paused"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class StepStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


class RiskLevel(str, Enum):
    NONE = "none"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class FeedbackChannel(str, Enum):
    TEXT = "text"
    SPEECH = "speech"
    VISUAL = "visual"
    HAPTIC = "haptic"
    SILENT = "silent"


class TerminalKind(str, Enum):
    DESKTOP = "desktop"
    TOUCH = "touch"
    MOBILE = "mobile"
    XR = "xr"
    AUTOMOTIVE = "automotive"
    ROBOTICS = "robotics"
    HEADLESS = "headless"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def now_ns() -> int:
    return time.time_ns()


def mono_ns() -> int:
    return time.monotonic_ns()


def _value(value):
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dataclasses._MISSING_TYPE):  # pragma: no cover
        return None
    return value


def to_jsonable(value: Any) -> Any:
    """Recursively convert AIP dataclasses to plain JSON values."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {k: to_jsonable(v) for k, v in dataclasses.asdict(value).items()}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [to_jsonable(v) for v in value]
    return value


def to_json(value: Any, *, indent: int | None = None) -> str:
    return json.dumps(to_jsonable(value), ensure_ascii=False, indent=indent)


def _from_enum(enum_cls, value, default):
    if value is None:
        return default
    try:
        return enum_cls(value)
    except ValueError:
        return default


# ---------------------------------------------------------------------------
# Coordinate spaces
# ---------------------------------------------------------------------------


@dataclass
class Transform:
    """Row-major 4x4 homogeneous transform.

    ``Transform.identity()`` is the identity.  ``T_world_device`` maps a point
    expressed in *device* coordinates into *world* coordinates.  AIP keeps the
    matrix explicit instead of guessing from device class.
    """

    matrix: Sequence[float] = field(default_factory=lambda: list(_IDENTITY))

    def __post_init__(self) -> None:
        if len(self.matrix) != 16:
            raise ValueError("Transform needs 16 values")

    @staticmethod
    def identity() -> "Transform":
        return Transform(list(_IDENTITY))

    @staticmethod
    def translation(x: float, y: float, z: float = 0.0) -> "Transform":
        m = list(_IDENTITY)
        m[3], m[7], m[11] = float(x), float(y), float(z)
        return Transform(m)

    @staticmethod
    def scale(x: float, y: float, z: float = 1.0) -> "Transform":
        return Transform([x, 0, 0, 0, 0, y, 0, 0, 0, 0, z, 0, 0, 0, 0, 1])

    def multiply(self, other: "Transform") -> "Transform":
        a, b = self.matrix, other.matrix
        out = [0.0] * 16
        for row in range(4):
            for col in range(4):
                out[row * 4 + col] = sum(a[row * 4 + k] * b[k * 4 + col] for k in range(4))
        return Transform(out)

    def apply_point(self, point: Sequence[float]) -> tuple[float, float, float]:
        x, y, z = (list(point) + [0.0, 0.0, 0.0])[:3]
        m = self.matrix
        w = m[12] * x + m[13] * y + m[14] * z + m[15]
        if w == 0:
            w = 1.0
        return (
            (m[0] * x + m[1] * y + m[2] * z + m[3]) / w,
            (m[4] * x + m[5] * y + m[6] * z + m[7]) / w,
            (m[8] * x + m[9] * y + m[10] * z + m[11]) / w,
        )

    def apply_direction(self, direction: Sequence[float]) -> tuple[float, float, float]:
        x, y, z = (list(direction) + [0.0, 0.0, 0.0])[:3]
        m = self.matrix
        return (
            m[0] * x + m[1] * y + m[2] * z,
            m[4] * x + m[5] * y + m[6] * z,
            m[8] * x + m[9] * y + m[10] * z,
        )

    def to_list(self) -> list[float]:
        return [float(v) for v in self.matrix]


_IDENTITY = (1.0, 0.0, 0.0, 0.0,
             0.0, 1.0, 0.0, 0.0,
             0.0, 0.0, 1.0, 0.0,
             0.0, 0.0, 0.0, 1.0)


@dataclass
class Bounds:
    x: float = 0.0
    y: float = 0.0
    width: float = 0.0
    height: float = 0.0
    space: CoordinateSpace = CoordinateSpace.SCREEN

    @property
    def center(self) -> tuple[float, float]:
        return (self.x + self.width / 2.0, self.y + self.height / 2.0)

    def contains(self, x: float, y: float) -> bool:
        return self.x <= x <= self.x + self.width and self.y <= y <= self.y + self.height


@dataclass
class Pose:
    position: tuple[float, float, float] = (0.0, 0.0, 0.0)
    orientation: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 1.0)
    space: CoordinateSpace = CoordinateSpace.WORLD
    transform: Transform | None = None


# ---------------------------------------------------------------------------
# Modality payloads
# ---------------------------------------------------------------------------


@dataclass
class TouchPayload:
    x: float
    y: float
    space: CoordinateSpace = CoordinateSpace.SCREEN
    gesture: str = "tap"
    pressure: float = 0.0
    pointers: int = 1

    type = "touch"


@dataclass
class PointerPayload:
    x: float
    y: float
    space: CoordinateSpace = CoordinateSpace.DESKTOP_LOGICAL
    button: str = "left"
    action: str = "click"
    clicks: int = 1


@dataclass
class KeyboardPayload:
    text: str = ""
    key: str = ""
    modifiers: list[str] = field(default_factory=list)


@dataclass
class VoicePayload:
    transcript: str = ""
    language: str = "zh"
    is_final: bool = True
    audio_path: str = ""
    duration_ms: int = 0


@dataclass
class GazePayload:
    x: float = 0.0
    y: float = 0.0
    space: CoordinateSpace = CoordinateSpace.GAZE_RAY
    origin: tuple[float, float, float] = (0.0, 0.0, 0.0)
    direction: tuple[float, float, float] = (0.0, 0.0, -1.0)
    dwell_ms: int = 0


@dataclass
class GesturePayload:
    gesture_type: str = "pinch"
    x: float = 0.0
    y: float = 0.0
    space: CoordinateSpace = CoordinateSpace.IMAGE_PIXEL
    landmarks: list[list[float]] = field(default_factory=list)


@dataclass
class SpatialPayload:
    pose: Pose = field(default_factory=Pose)
    anchors: list[str] = field(default_factory=list)


PAYLOAD_TYPES = {
    "touch": TouchPayload,
    "pointer": PointerPayload,
    "keyboard": KeyboardPayload,
    "voice": VoicePayload,
    "gaze": GazePayload,
    "gesture": GesturePayload,
    "spatial": SpatialPayload,
}


def payload_to_dict(payload: Any) -> dict:
    if payload is None:
        return {}
    return to_jsonable(payload)


def payload_from_dict(kind: str, value: Mapping[str, Any] | None):
    if not value:
        return None
    cls = PAYLOAD_TYPES.get(str(kind))
    if cls is None:
        return dict(value)
    kwargs = {}
    for item in dataclasses.fields(cls):
        if item.name in value:
            kwargs[item.name] = value[item.name]
    if cls in (TouchPayload, PointerPayload, GazePayload, GesturePayload):
        if "space" in kwargs:
            kwargs["space"] = _from_enum(CoordinateSpace, kwargs["space"], CoordinateSpace.SCREEN)
    if cls is VoicePayload:
        pass
    try:
        return cls(**kwargs)
    except TypeError:
        return dict(value)


# ---------------------------------------------------------------------------
# Core objects
# ---------------------------------------------------------------------------


@dataclass
class InputEvent:
    event_id: str = field(default_factory=lambda: new_id("evt"))
    session_id: str = ""
    device_id: str = ""
    modality: Modality = Modality.UNSPECIFIED
    monotonic_ns: int = field(default_factory=mono_ns)
    wall_time_ns: int = field(default_factory=now_ns)
    confidence: float = 1.0
    coordinate_space: CoordinateSpace = CoordinateSpace.UNSPECIFIED
    payload_type: str = ""
    payload: Any = None
    source: str = ""
    context_id: str = ""
    version: str = AIP_VERSION
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.modality = _from_enum(Modality, self.modality, Modality.UNSPECIFIED)
        self.coordinate_space = _from_enum(CoordinateSpace, self.coordinate_space,
                                           CoordinateSpace.UNSPECIFIED)
        if not self.payload_type and self.payload is not None:
            self.payload_type = getattr(self.payload, "type", type(self.payload).__name__)
        self.confidence = max(0.0, min(1.0, float(self.confidence)))

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "event_id": self.event_id,
            "session_id": self.session_id,
            "device_id": self.device_id,
            "modality": self.modality.value,
            "monotonic_ns": self.monotonic_ns,
            "wall_time_ns": self.wall_time_ns,
            "confidence": self.confidence,
            "coordinate_space": self.coordinate_space.value,
            "payload_type": self.payload_type,
            "payload": payload_to_dict(self.payload),
            "source": self.source,
            "context_id": self.context_id,
            "meta": to_jsonable(self.meta),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "InputEvent":
        payload = payload_from_dict(str(value.get("payload_type") or ""), value.get("payload"))
        return cls(
            event_id=str(value.get("event_id") or new_id("evt")),
            session_id=str(value.get("session_id") or ""),
            device_id=str(value.get("device_id") or ""),
            modality=_from_enum(Modality, value.get("modality"), Modality.UNSPECIFIED),
            monotonic_ns=int(value.get("monotonic_ns") or mono_ns()),
            wall_time_ns=int(value.get("wall_time_ns") or now_ns()),
            confidence=float(value.get("confidence") or 1.0),
            coordinate_space=_from_enum(CoordinateSpace, value.get("coordinate_space"),
                                        CoordinateSpace.UNSPECIFIED),
            payload_type=str(value.get("payload_type") or ""),
            payload=payload,
            source=str(value.get("source") or ""),
            context_id=str(value.get("context_id") or ""),
            version=str(value.get("version") or AIP_VERSION),
            meta=dict(value.get("meta") or {}),
        )


@dataclass
class ObjectReference:
    object_id: str = field(default_factory=lambda: new_id("obj"))
    kind: str = "unknown"          # window | app | file | url | document | ui_node | spatial
    label: str = ""
    uri: str = ""
    bounds: Bounds | None = None
    pose: Pose | None = None
    confidence: float = 1.0
    attributes: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return to_jsonable(self)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ObjectReference":
        bounds = value.get("bounds")
        if isinstance(bounds, Mapping):
            bounds = Bounds(
                x=float(bounds.get("x") or 0),
                y=float(bounds.get("y") or 0),
                width=float(bounds.get("width") or 0),
                height=float(bounds.get("height") or 0),
                space=_from_enum(CoordinateSpace, bounds.get("space"), CoordinateSpace.SCREEN),
            )
        pose = value.get("pose")
        if isinstance(pose, Mapping):
            pose = Pose(position=tuple(pose.get("position") or (0, 0, 0)),
                        orientation=tuple(pose.get("orientation") or (0, 0, 0, 1)),
                        space=_from_enum(CoordinateSpace, pose.get("space"), CoordinateSpace.WORLD))
        return cls(
            object_id=str(value.get("object_id") or new_id("obj")),
            kind=str(value.get("kind") or "unknown"),
            label=str(value.get("label") or ""),
            uri=str(value.get("uri") or ""),
            bounds=bounds,
            pose=pose,
            confidence=float(value.get("confidence") or 1.0),
            attributes=dict(value.get("attributes") or {}),
        )


@dataclass
class InteractionContext:
    context_id: str = field(default_factory=lambda: new_id("ctx"))
    session_id: str = ""
    device_id: str = ""
    terminal: TerminalKind = TerminalKind.DESKTOP
    locale: str = "zh-CN"
    timezone: str = ""
    active_app: str = ""
    active_window: str = ""
    task_id: str = ""
    objects: list[ObjectReference] = field(default_factory=list)
    environment: dict[str, Any] = field(default_factory=dict)
    history: list[dict[str, Any]] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return to_jsonable(self)


@dataclass
class Intent:
    intent_id: str = field(default_factory=lambda: new_id("int"))
    kind: IntentKind = IntentKind.UNKNOWN
    confidence: float = 0.0
    utterance: str = ""
    object_refs: list[ObjectReference] = field(default_factory=list)
    slots: dict[str, Any] = field(default_factory=dict)
    source: str = "rule"
    needs_plan: bool = True
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return to_jsonable(self)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Intent":
        return cls(
            intent_id=str(value.get("intent_id") or new_id("int")),
            kind=_from_enum(IntentKind, value.get("kind"), IntentKind.UNKNOWN),
            confidence=float(value.get("confidence") or 0.0),
            utterance=str(value.get("utterance") or ""),
            object_refs=[ObjectReference.from_dict(v) for v in value.get("object_refs") or []],
            slots=dict(value.get("slots") or {}),
            source=str(value.get("source") or "rule"),
            needs_plan=bool(value.get("needs_plan", True)),
            raw=dict(value.get("raw") or {}),
        )


@dataclass
class ActionStep:
    step_id: str = field(default_factory=lambda: new_id("step"))
    label: str = ""
    capability: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    depends_on: list[str] = field(default_factory=list)
    risk: RiskLevel = RiskLevel.LOW
    requires_confirmation: bool = False
    status: StepStatus = StepStatus.PENDING
    result: Any = None
    error: str = ""
    attempts: int = 0
    started_at: str = ""
    finished_at: str = ""

    def to_dict(self) -> dict:
        return to_jsonable(self)


@dataclass
class ActionPlan:
    plan_id: str = field(default_factory=lambda: new_id("plan"))
    task_id: str = ""
    goal: str = ""
    steps: list[ActionStep] = field(default_factory=list)
    policy: dict[str, Any] = field(default_factory=dict)
    direct: bool = False
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return to_jsonable(self)


@dataclass
class Citation:
    url: str = ""
    title: str = ""
    snippet: str = ""
    cited_text: str = ""

    def to_dict(self) -> dict:
        return to_jsonable(self)


@dataclass
class Artifact:
    path: str = ""
    name: str = ""
    kind: str = ""
    mime: str = ""
    size: int = 0
    preview: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return to_jsonable(self)


@dataclass
class Feedback:
    feedback_id: str = field(default_factory=lambda: new_id("fb"))
    channel: FeedbackChannel = FeedbackChannel.TEXT
    text: str = ""
    speech_text: str = ""
    citations: list[Citation] = field(default_factory=list)
    artifacts: list[Artifact] = field(default_factory=list)
    actions: list[dict[str, Any]] = field(default_factory=list)
    severity: str = "info"
    terminal: TerminalKind = TerminalKind.DESKTOP
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return to_jsonable(self)


@dataclass
class Task:
    task_id: str = field(default_factory=lambda: new_id("task"))
    session_id: str = ""
    device_id: str = ""
    goal: str = ""
    status: TaskStatus = TaskStatus.CREATED
    plan: ActionPlan | None = None
    result: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    created_at: str = ""
    updated_at: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return to_jsonable(self)


@dataclass
class AIPEnvelope:
    """Wire wrapper for gRPC/WebSocket/Unix-socket transport."""

    type: str = "event"          # event | intent | plan | feedback | task
    payload: Any = None
    version: str = AIP_VERSION
    trace_id: str = field(default_factory=lambda: new_id("trace"))
    timestamp_ns: int = field(default_factory=now_ns)

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "type": self.type,
            "trace_id": self.trace_id,
            "timestamp_ns": self.timestamp_ns,
            "payload": to_jsonable(self.payload),
        }

    @classmethod
    def event(cls, event: InputEvent, trace_id: str = "") -> "AIPEnvelope":
        return cls(type="event", payload=event, trace_id=trace_id or new_id("trace"))


# ---------------------------------------------------------------------------
# Schema snapshot for /v1/aip/schema and future Protobuf generation
# ---------------------------------------------------------------------------


def schema() -> dict:
    return {
        "version": AIP_VERSION,
        "modalities": [m.value for m in Modality],
        "coordinate_spaces": [c.value for c in CoordinateSpace],
        "intent_kinds": [i.value for i in IntentKind],
        "task_status": [s.value for s in TaskStatus],
        "feedback_channels": [c.value for c in FeedbackChannel],
        "objects": [
            "InputEvent", "ObjectReference", "InteractionContext", "Intent",
            "ActionPlan", "ActionStep", "Feedback", "Task", "AIPEnvelope",
        ],
        "transport": {
            "local": "unix://$XDG_RUNTIME_DIR/aether/aip.sock (planned)",
            "http": "http://127.0.0.1:8765/v1/aip/event",
            "remote": "gRPC/Protobuf aether.aip.v1 (planned)",
        },
        "notes": [
            "All coordinates must carry a CoordinateSpace and, when relevant, a Transform.",
            "Clients should preserve unknown fields for forward compatibility.",
        ],
    }


def merge_events(events: Iterable[InputEvent]) -> list[InputEvent]:
    """Stable de-duplication by event id."""
    seen: set[str] = set()
    out: list[InputEvent] = []
    for event in events:
        if event.event_id in seen:
            continue
        seen.add(event.event_id)
        out.append(event)
    return out


def distance(a: Sequence[float], b: Sequence[float]) -> float:
    return math.sqrt(sum((float(x) - float(y)) ** 2 for x, y in zip(a, b)))


# ---------------------------------------------------------------------------
# Declarative Agent OS model
# ---------------------------------------------------------------------------

class AgentType(str, Enum):
    BUILTIN = "builtin"
    CUSTOM = "custom"
    STORE = "store"
    A2A = "a2a"


class AgentExecutionMode(str, Enum):
    MAIN = "main"
    SUB = "sub"


class AgentCapability(str, Enum):
    ENABLE_SUB_AGENT = "enable_sub_agent"
    ENABLE_MAIN_MEMORY = "enable_main_memory"
    ENABLE_MULTI_CHAT = "enable_multi_chat"
    ENABLE_CALLABLE = "enable_callable"
    ENABLE_CALL_AS_TOOL = "enable_call_as_tool"
    ENABLE_STANDALONE_PAGE = "enable_standalone_page"
    ENABLE_ISLAND_NOTIFICATION = "enable_island_notification"


class ContextMode(str, Enum):
    DEFAULT = "default"
    LITE = "lite"


@dataclass
class AgentLlmOverride:
    model_id: str = ""
    provider: str = ""
    enable_thinking: bool = False
    temperature: float = 0.3
    context_window: int = 0
    max_output_tokens: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id, "provider": self.provider,
            "enable_thinking": self.enable_thinking,
            "temperature": self.temperature,
            "context_window": self.context_window,
            "max_output_tokens": self.max_output_tokens,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any] | None) -> "AgentLlmOverride":
        value = value if isinstance(value, Mapping) else {}
        return cls(
            model_id=str(value.get("model_id") or ""),
            provider=str(value.get("provider") or ""),
            enable_thinking=value.get("enable_thinking") is True,
            temperature=float(value.get("temperature") or 0.3),
            context_window=int(value.get("context_window") or 0),
            max_output_tokens=int(value.get("max_output_tokens") or 0),
        )


@dataclass
class AgentLlmContext:
    mode: ContextMode = ContextMode.DEFAULT
    auto_compact: bool = True
    auto_ratio: float = 0.8
    reactive_ratio: float = 0.95
    reactive_turns: int = 2
    discard_turns: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode.value, "auto_compact": self.auto_compact,
            "auto_ratio": self.auto_ratio, "reactive_ratio": self.reactive_ratio,
            "reactive_turns": self.reactive_turns,
            "discard_turns": self.discard_turns,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any] | None) -> "AgentLlmContext":
        value = value if isinstance(value, Mapping) else {}
        try:
            mode = ContextMode(str(value.get("mode") or "default"))
        except ValueError:
            mode = ContextMode.DEFAULT
        return cls(
            mode=mode,
            auto_compact=value.get("auto_compact") is not False,
            auto_ratio=float(value.get("auto_ratio") or 0.8),
            reactive_ratio=float(value.get("reactive_ratio") or 0.95),
            reactive_turns=int(value.get("reactive_turns") or 2),
            discard_turns=int(value.get("discard_turns") or 0),
        )


@dataclass
class AgentProfile:
    display_name: str = ""
    avatar: str = ""
    signature: str = ""
    personality: str = ""
    expertise: list[str] = field(default_factory=list)
    welcome_hi: str = ""
    welcome_hi_description: str = ""
    welcome_options: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "display_name": self.display_name, "avatar": self.avatar,
            "signature": self.signature, "personality": self.personality,
            "expertise": list(self.expertise),
            "welcome_hi": self.welcome_hi,
            "welcome_hi_description": self.welcome_hi_description,
            "welcome_options": list(self.welcome_options),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any] | None) -> "AgentProfile":
        value = value if isinstance(value, Mapping) else {}
        return cls(
            display_name=str(value.get("display_name") or ""),
            avatar=str(value.get("avatar") or ""),
            signature=str(value.get("signature") or ""),
            personality=str(value.get("personality") or ""),
            expertise=[str(item) for item in value.get("expertise") or ()],
            welcome_hi=str(value.get("welcome_hi") or ""),
            welcome_hi_description=str(value.get("welcome_hi_description") or ""),
            welcome_options=[str(item) for item in value.get("welcome_options") or ()],
        )


@dataclass
class SubAgentDefinition:
    name: str
    description: str = ""
    enabled: bool = True
    type: AgentType = AgentType.CUSTOM
    prompt_file: str = ""
    prompt_txt: str = ""
    tools_allowlist: list[str] = field(default_factory=list)
    max_iterations: int = 12

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "description": self.description,
            "enabled": self.enabled, "type": self.type.value,
            "prompt_file": self.prompt_file, "prompt_txt": self.prompt_txt,
            "tools_allowlist": list(self.tools_allowlist),
            "max_iterations": self.max_iterations,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "SubAgentDefinition":
        value = value if isinstance(value, Mapping) else {}
        try:
            kind = AgentType(str(value.get("type") or "custom"))
        except ValueError:
            kind = AgentType.CUSTOM
        return cls(
            name=str(value.get("name") or "subagent"),
            description=str(value.get("description") or ""),
            enabled=value.get("enabled") is not False,
            type=kind,
            prompt_file=str(value.get("prompt_file") or ""),
            prompt_txt=str(value.get("prompt_txt") or ""),
            tools_allowlist=[str(item) for item in value.get("tools_allowlist") or ()],
            max_iterations=max(1, int(value.get("max_iterations") or 12)),
        )


@dataclass
class AgentDefinition:
    id: str
    name: str
    description: str = ""
    type: AgentType = AgentType.CUSTOM
    execution_mode: AgentExecutionMode = AgentExecutionMode.MAIN
    capabilities: set[AgentCapability] = field(default_factory=set)
    prompt_file: str = ""
    prompt_txt: str = ""
    system_prompt: str = ""
    tools_allowlist: list[str] = field(default_factory=list)
    tools_denylist: list[str] = field(default_factory=list)
    preload_tools: list[str] = field(default_factory=list)
    skill_paths: list[str] = field(default_factory=list)
    mcp_allowlist: list[str] = field(default_factory=list)
    mcp_denylist: list[str] = field(default_factory=list)
    llm: AgentLlmOverride = field(default_factory=AgentLlmOverride)
    llm_context: AgentLlmContext = field(default_factory=AgentLlmContext)
    max_iterations: int = 12
    max_agent_depth: int = 3
    use_history: bool = True
    enable_tool_events: bool = True
    profile: AgentProfile = field(default_factory=AgentProfile)
    scope: list[str] = field(default_factory=list)
    rejects: str = ""
    search_hint: str = ""
    summary: str = ""
    tags: list[str] = field(default_factory=list)
    version: str = "0.0.1"
    enabled: bool = True
    icon: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def has(self, capability: AgentCapability | str) -> bool:
        value = capability if isinstance(capability, AgentCapability) else AgentCapability(str(capability))
        return value in self.capabilities

    def effective_system_prompt(self, *, base_dir: str | Path = "") -> str:
        parts = [self.system_prompt.strip()] if self.system_prompt.strip() else []
        if self.prompt_txt.strip():
            parts.append(self.prompt_txt.strip())
        if self.prompt_file and base_dir:
            path = Path(base_dir).expanduser() / self.prompt_file
            try:
                parts.append(path.read_text(encoding="utf-8")[:60000])
            except OSError:
                pass
        return "\n\n".join(part for part in parts if part)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "description": self.description,
            "type": self.type.value,
            "execution_mode": self.execution_mode.value,
            "capabilities": sorted(item.value for item in self.capabilities),
            "prompt_file": self.prompt_file, "prompt_txt": self.prompt_txt,
            "system_prompt": self.system_prompt,
            "tools_allowlist": list(self.tools_allowlist),
            "tools_denylist": list(self.tools_denylist),
            "preload_tools": list(self.preload_tools),
            "skill_paths": list(self.skill_paths),
            "mcp_allowlist": list(self.mcp_allowlist),
            "mcp_denylist": list(self.mcp_denylist),
            "llm": self.llm.to_dict(), "llm_context": self.llm_context.to_dict(),
            "max_iterations": self.max_iterations,
            "max_agent_depth": self.max_agent_depth,
            "use_history": self.use_history,
            "enable_tool_events": self.enable_tool_events,
            "profile": self.profile.to_dict(), "scope": list(self.scope),
            "rejects": self.rejects, "search_hint": self.search_hint,
            "summary": self.summary, "tags": list(self.tags),
            "version": self.version, "enabled": self.enabled,
            "icon": self.icon, "meta": dict(self.meta),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "AgentDefinition":
        value = value if isinstance(value, Mapping) else {}
        try:
            kind = AgentType(str(value.get("type") or "custom"))
        except ValueError:
            kind = AgentType.CUSTOM
        try:
            mode = AgentExecutionMode(str(value.get("execution_mode") or "main"))
        except ValueError:
            mode = AgentExecutionMode.MAIN
        capabilities = set()
        for item in value.get("capabilities") or ():
            try:
                capabilities.add(AgentCapability(str(item)))
            except ValueError:
                continue
        return cls(
            id=str(value.get("id") or "agent"),
            name=str(value.get("name") or value.get("id") or "Agent"),
            description=str(value.get("description") or ""),
            type=kind, execution_mode=mode, capabilities=capabilities,
            prompt_file=str(value.get("prompt_file") or ""),
            prompt_txt=str(value.get("prompt_txt") or ""),
            system_prompt=str(value.get("system_prompt") or ""),
            tools_allowlist=[str(item) for item in value.get("tools_allowlist") or ()],
            tools_denylist=[str(item) for item in value.get("tools_denylist") or ()],
            preload_tools=[str(item) for item in value.get("preload_tools") or ()],
            skill_paths=[str(item) for item in value.get("skill_paths") or ()],
            mcp_allowlist=[str(item) for item in value.get("mcp_allowlist") or ()],
            mcp_denylist=[str(item) for item in value.get("mcp_denylist") or ()],
            llm=AgentLlmOverride.from_dict(value.get("llm")),
            llm_context=AgentLlmContext.from_dict(value.get("llm_context")),
            max_iterations=max(1, int(value.get("max_iterations") or 12)),
            max_agent_depth=max(0, int(value.get("max_agent_depth") or 3)),
            use_history=value.get("use_history") is not False,
            enable_tool_events=value.get("enable_tool_events") is not False,
            profile=AgentProfile.from_dict(value.get("profile")),
            scope=[str(item) for item in value.get("scope") or ()],
            rejects=str(value.get("rejects") or ""),
            search_hint=str(value.get("search_hint") or ""),
            summary=str(value.get("summary") or ""),
            tags=[str(item) for item in value.get("tags") or ()],
            version=str(value.get("version") or "0.0.1"),
            enabled=value.get("enabled") is not False,
            icon=str(value.get("icon") or ""),
            meta=dict(value.get("meta") or {}),
        )
