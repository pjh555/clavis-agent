"""Bridge shell events into typed AIP InputEvents.

All interactions (wake, voice, click, window change, tick) become the same
protocol object the rest of AIF already understands, so they can be stored,
replayed and routed through one pipeline instead of ad-hoc dicts.
"""
from __future__ import annotations

from typing import Any

from ..protocol import CoordinateSpace, InputEvent, Modality, new_id

KIND_MODALITY = {
    "wake": Modality.VOICE,
    "voice": Modality.VOICE,
    "user": Modality.KEYBOARD,
    "click": Modality.POINTER,
    "window": Modality.UNSPECIFIED,
    "tick": Modality.UNSPECIFIED,
}


def to_input_event(event: dict[str, Any], *, session_id: str = "",
                   device_id: str = "") -> InputEvent:
    value = event if isinstance(event, dict) else {}
    kind = str(value.get("kind") or value.get("source") or "tick")
    payload = dict(value.get("payload") or value)
    return InputEvent(
        event_id=str(value.get("event_id") or new_id("evt")),
        session_id=str(value.get("session_id") or session_id),
        device_id=str(value.get("device_id") or device_id),
        modality=KIND_MODALITY.get(kind, Modality.UNSPECIFIED),
        confidence=float(value.get("confidence") or 1.0),
        coordinate_space=CoordinateSpace.UNSPECIFIED,
        payload_type="interaction." + kind,
        payload=payload,
        source="interaction",
        meta={"kind": kind, "text": str(payload.get("text") or "")[:200]})
