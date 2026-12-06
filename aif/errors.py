"""Stable error taxonomy shared by tasks, tools, routes and traces."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class ErrorKind(str, Enum):
    NONE = "none"
    PERMISSION_DENIED = "permission_denied"
    NEEDS_APPROVAL = "needs_approval"
    UNCERTAIN_OPERATION = "uncertain_operation"
    PROVIDER_ERROR = "provider_error"
    NETWORK_ERROR = "network_error"
    VALIDATION_ERROR = "validation_error"
    GROUNDING_ERROR = "grounding_error"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    TOOL_ERROR = "tool_error"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Failure:
    kind: ErrorKind
    message: str = ""
    retryable: bool = False

    def as_dict(self) -> dict:
        return {"kind": self.kind.value, "message": self.message,
                "retryable": self.retryable}
