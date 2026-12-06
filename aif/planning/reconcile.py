"""Reconcile a failed action against its postcondition.

A side effect can fail after the handler has already mutated the world. Before
replanning or retrying, the runtime asks this reconciler whether the
postcondition now holds.  ``done`` short-circuits the failure, ``not_done``
allows a safe replacement, and ``unknown`` pauses for human verification.
"""
from __future__ import annotations

from typing import Any

from .models import Evidence, PlanNode
from .replan import _pre_effect_failure
from .runtime import NodeContext, NodeResult, PlanRun
from ..operations import CLAIMED, DONE, FAILED, PENDING, RUNNING, UNCERTAIN
from ..taint import SIDE_EFFECTS


class JournalReconciler:
    """Prefer durable operation-journal evidence over guessing from errors."""

    def __init__(self, journal: Any, verifier: Any | None = None):
        self.journal = journal
        self.verifier = VerifierReconciler(verifier) if verifier is not None else None

    def __call__(self, node: PlanNode, error: str, run: PlanRun,
                 context: NodeContext) -> dict[str, Any] | str:
        operation_id = str(node.metadata.get("operation_id") or "")
        if operation_id and self.journal is not None:
            try:
                record = self.journal.get(operation_id)
            except Exception:
                record = None
            if record is not None:
                if record.status == DONE:
                    return {"status": "done", "output": record.output,
                            "reason": "operation journal already committed"}
                if record.status in (FAILED, PENDING, CLAIMED):
                    return "not_done"
                if record.status in (RUNNING, UNCERTAIN):
                    return {"status": "unknown",
                            "reason": "operation journal is uncertain"}
        if self.verifier is not None:
            return self.verifier(node, error, run, context)
        return "unknown" if node.capability in SIDE_EFFECTS else "not_done"


class VerifierReconciler:
    def __init__(self, verifier: Any):
        self.verifier = getattr(verifier, "verify", verifier)

    def __call__(self, node: PlanNode, error: str, run: PlanRun,
                 context: NodeContext) -> dict[str, Any] | str:
        if not node.verify:
            if node.capability in SIDE_EFFECTS:
                return "unknown"
            return "not_done"
        try:
            value = self.verifier(node, NodeResult(True), context)
        except Exception:
            return "not_done" if _pre_effect_failure(error, node) else "unknown"
        ok = bool(getattr(value, "ok", value is True))
        if ok:
            evidence = list(getattr(value, "evidence", []) or [])
            return {"status": "done",
                    "evidence": [item.as_dict() if hasattr(item, "as_dict")
                                 else item for item in evidence]}
        if _pre_effect_failure(error, node):
            return "not_done"
        return {"status": "unknown",
                "reason": "动作失败后无法确认副作用是否已经发生"}
