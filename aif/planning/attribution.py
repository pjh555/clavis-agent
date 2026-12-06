"""Failure attribution and credit assignment for plan runs.

A plan-level success/failure bit is too coarse to learn from.  This module
classifies the first meaningful failure, records the node/capability that owns
it, and produces simple upstream credit so the value model and plan memory can
learn *where* a run went wrong.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from .models import NodeStatus, PlanStatus


class FailureKind(str, Enum):
    PLANNING = "planning"
    GROUNDING = "grounding"
    ACTION = "action"
    VERIFICATION = "verification"
    PERMISSION = "permission"
    PROVIDER = "provider"
    CONTEXT = "context"
    TIMEOUT = "timeout"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Attribution:
    kind: FailureKind
    node_id: str = ""
    capability: str = ""
    detail: str = ""
    credits: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value, "node_id": self.node_id,
            "capability": self.capability, "detail": self.detail,
            "credits": dict(self.credits),
        }


def classify_error(error: str, node: Any = None) -> FailureKind:
    text = str(error or "").casefold()
    if any(token in text for token in (
            "permission", "权限", "审批", "allow_", "拒绝", "forbidden")):
        return FailureKind.PERMISSION
    if any(token in text for token in (
            "timeout", "超时", "budget", "deadline")):
        return FailureKind.TIMEOUT
    if any(token in text for token in (
            "postcondition", "verification", "verify", "验证", "evidence")):
        return FailureKind.VERIFICATION
    if any(token in text for token in (
            "grounding", "定位", "找不到", "element", "bbox", "坐标")):
        return FailureKind.GROUNDING
    if any(token in text for token in (
            "provider", "upstream", "模型", "401", "403", "429", "5xx",
            "api key", "rate limit")):
        return FailureKind.PROVIDER
    if any(token in text for token in (
            "context", "token", "上下文", "上下文长度", "窗口")):
        return FailureKind.CONTEXT
    if any(token in text for token in (
            "unknown capability", "no capability", "未知能力", "planner",
            "规划", "no plan")):
        return FailureKind.PLANNING
    if node is not None and getattr(node, "capability", ""):
        return FailureKind.ACTION
    return FailureKind.UNKNOWN


def attribute_run(run: Any) -> Attribution:
    plan = getattr(run, "plan", None)
    nodes = list(getattr(plan, "nodes", []) or [])
    failed = [node for node in nodes if node.status in (
        NodeStatus.FAILED, NodeStatus.SKIPPED, NodeStatus.UNCERTAIN)]
    status = getattr(run, "status", "")
    status_value = status.value if hasattr(status, "value") else str(status)
    if not failed:
        if status_value in (PlanStatus.SUCCEEDED.value, PlanStatus.PAUSED.value):
            return Attribution(FailureKind.UNKNOWN)
        return Attribution(
            FailureKind.PLANNING, detail=str(getattr(run, "error", "") or ""),
            credits={})
    node = failed[0]
    kind = classify_error(str(node.error or getattr(run, "error", "") or ""),
                          node)
    credits = {node.id: -1.0}
    # A failed dependency contaminates its downstream nodes; give the upstream
    # node a small negative credit too so plan-level learning is not blind.
    by_id = {item.id: item for item in nodes}
    for item in nodes:
        if node.id in (item.depends_on or ()):
            credits[item.id] = credits.get(item.id, 0.0) - 0.25
    return Attribution(
        kind=kind, node_id=node.id, capability=node.capability,
        detail=str(node.error or getattr(run, "error", "") or "")[:500],
        credits=credits,
    )
