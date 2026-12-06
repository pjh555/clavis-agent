"""Semantic preflight checks for typed plans.

Structural validation answers "is this a valid DAG?".  Semantic validation
asks whether the graph can plausibly succeed in the current environment:
capabilities exist, blockers are handled, side effects have evidence, and
resource conflicts are ordered.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from .models import NodeKind, TaskPlan


@dataclass(frozen=True)
class SemanticIssue:
    kind: str
    node_id: str
    message: str
    severity: str = "error"   # error | warning

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "node_id": self.node_id,
                "message": self.message, "severity": self.severity}


@dataclass
class SemanticEnvironment:
    active_app: str = ""
    page_state: str = ""
    screen_text: str = ""
    capabilities: frozenset[str] = frozenset()
    blockers: tuple[str, ...] = ()
    resources: set[str] = field(default_factory=set)


@dataclass
class SemanticValidation:
    ok: bool
    issues: tuple[SemanticIssue, ...] = ()

    @property
    def errors(self) -> tuple[SemanticIssue, ...]:
        return tuple(item for item in self.issues if item.severity == "error")

    @property
    def warnings(self) -> tuple[SemanticIssue, ...]:
        return tuple(item for item in self.issues if item.severity == "warning")

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "issues": [item.as_dict() for item in self.issues]}


def validate_semantics(plan: TaskPlan,
                       environment: SemanticEnvironment | None = None) -> SemanticValidation:
    env = environment or SemanticEnvironment()
    issues: list[SemanticIssue] = []
    by_id = plan.node_map()
    side_effects = [node for node in plan.nodes
                    if node.kind is NodeKind.ACT and node.capability
                    and node.capability not in ("read_url", "read_attachment",
                                                "web_search", "list_windows",
                                                "get_clipboard", "observe")]
    if env.blockers:
        blockers = ", ".join(env.blockers)
        for node in plan.nodes:
            if node.capability in ("app_task", "android_semantic",
                                   "android_tap", "desktop_move", "desktop_click"):
                deps = [by_id.get(item) for item in node.depends_on]
                dismiss = any(dep and dep.capability in (
                    "android_keyevent", "desktop_click", "app_task") and
                    any(word in str(dep.goal).casefold()
                        for word in ("关闭", "取消", "dismiss", "close"))
                    for dep in deps)
                if not dismiss:
                    issues.append(SemanticIssue(
                        "blocker", node.id,
                        f"当前存在阻断（{blockers}），但没有先处理它的前置节点"))
    if env.capabilities:
        for node in plan.nodes:
            if node.capability and node.capability not in env.capabilities:
                issues.append(SemanticIssue(
                    "capability", node.id,
                    f"当前环境不提供能力 {node.capability}"))
    for node in side_effects:
        if not node.verify:
            issues.append(SemanticIssue(
                "verification", node.id,
                "有副作用的节点没有后置条件，无法判断是否真正完成",
                "warning"))
        if node.metadata.get("risk") in ("high", "critical") and not any(
                dep and dep.kind is NodeKind.VERIFY for dep in
                [by_id.get(item) for item in node.depends_on]):
            issues.append(SemanticIssue(
                "risk", node.id,
                "高风险节点没有独立验证节点", "warning"))
    # Same resource, side effects, no dependency ordering.
    seen: dict[str, str] = {}
    for node in side_effects:
        for resource in node.resources:
            previous = seen.get(resource)
            if previous and previous not in node.depends_on:
                issues.append(SemanticIssue(
                    "resource", node.id,
                    f"资源 {resource} 被并行修改，但 {node.id} 未依赖 {previous}"))
            seen[resource] = node.id
    if env.screen_text and plan.nodes:
        for node in plan.nodes:
            if node.capability != "app_task":
                continue
            goal = str(node.arguments.get("goal") or "").casefold()
            if len(goal) >= 3 and goal not in env.screen_text.casefold():
                issues.append(SemanticIssue(
                    "target", node.id,
                    "app_task 目标未在当前屏幕文本中出现，可能需要先导航或澄清",
                    "warning"))
    errors = [item for item in issues if item.severity == "error"]
    return SemanticValidation(not errors, tuple(issues))
