"""Machine-checkable response contracts for the loopback HTTP surface.

These are intentionally small: they pin the fields the QML shell actually
reads, so a rename in a handler cannot silently break the client. Streaming
and health/diagnostic endpoints are exempt by design.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

RouteKey = tuple[str, str]


@dataclass(frozen=True)
class Contract:
    required: Mapping[str, type | tuple[type, ...]]
    statuses: tuple[int, ...] = (200,)

    def validate(self, status: int, body: Any) -> list[str]:
        errors: list[str] = []
        if self.statuses and status not in self.statuses:
            errors.append(f"status {status} not in {self.statuses}")
        if not isinstance(body, dict):
            return errors + ["body is not an object"]
        for field, expected in self.required.items():
            if field not in body:
                errors.append(f"missing field: {field}")
            elif not isinstance(body[field], expected):
                errors.append(f"field {field} has wrong type: {type(body[field]).__name__}")
        return errors


SCHEMAS: dict[RouteKey, Contract] = {
    ("POST", "/v1/chat"): Contract({"reply": str, "session_id": str}),
    ("POST", "/v1/intent/act"): Contract({"ok": bool, "acted": bool}),
    ("POST", "/v1/companion/app-open"): Contract({"ok": bool, "turn_id": int}),
    ("POST", "/v1/companion/execute"): Contract({"ok": bool, "status": str}, (200, 400, 409)),
    ("GET", "/v1/aif/tasks"): Contract({"ok": bool, "tasks": list}),
    ("GET", "/v1/aif/capabilities"): Contract({"ok": bool, "names": list}),
    ("GET", "/v1/interaction/wait"): Contract({"ok": bool, "generation": int}),
    ("GET", "/v1/interaction/snapshot"): Contract(
        {"ok": bool, "last": dict, "generation": int}),
    ("GET", "/v1/companion/state"): Contract({"ok": bool}),
}

# Fields the QML shell reads from each response. Keep in sync with
# Services/AgentService.qml and Services/InteractionService.qml.
QML_FIELDS: dict[RouteKey, tuple[str, ...]] = {
    ("POST", "/v1/chat"): ("reply", "session_id"),
    ("POST", "/v1/companion/execute"): ("ok", "status"),
    ("GET", "/v1/interaction/snapshot"): ("last", "generation"),
    ("GET", "/v1/companion/state"): ("ok",),
}

# Routes whose body is a stream, a plain status, or an external proxy.
EXEMPT: frozenset[RouteKey] = frozenset({
    ("GET", "/v1/interaction/stream"),
    ("GET", "/health"),
})


def validate_response(key: RouteKey, status: int, body: Any) -> list[str]:
    contract = SCHEMAS.get(key)
    if contract is None:
        return []
    return contract.validate(status, body)


def missing_contracts(routes: list[RouteKey]) -> list[RouteKey]:
    """Routes without a schema and without an explicit exemption."""
    return [key for key in routes if key not in SCHEMAS and key not in EXEMPT]
