"""Aether Interaction Framework (AIF) - Python reference runtime.

This package is the working implementation of the architecture described in
``docs/aether-interaction-framework.md``.  The C++20 core will mirror the same
layer contracts; keeping the Python reference small and typed makes the
migration testable.
"""
from .protocol import (
    AIP_VERSION, AIPEnvelope, ActionPlan, ActionStep, Bounds, Citation,
    CoordinateSpace, Feedback, FeedbackChannel, InputEvent, Intent, IntentKind,
    InteractionContext, Modality, ObjectReference, Pose, RiskLevel, Task,
    TaskStatus, TerminalKind, Transform, new_id, schema, to_jsonable,
)
from .runtime import AIFRuntime, build_runtime

__all__ = [
    "AIP_VERSION", "AIPEnvelope", "ActionPlan", "ActionStep", "Bounds", "Citation",
    "CoordinateSpace", "Feedback", "FeedbackChannel", "InputEvent", "Intent",
    "IntentKind", "InteractionContext", "Modality", "ObjectReference", "Pose",
    "RiskLevel", "Task", "TaskStatus", "TerminalKind", "Transform", "new_id",
    "schema", "to_jsonable", "AIFRuntime", "build_runtime",
]
