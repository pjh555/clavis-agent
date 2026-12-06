"""Model-backed plan repair for failed read-only plan nodes.

The runtime owns substitution semantics; this module only turns a failed node
plus its error into a bounded replacement fragment.  Side-effecting nodes are
never automatically replanned: repeating an action whose effect may have
partially happened is unsafe.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

from .models import NodeKind, NodeStatus, PlanNode, TaskPlan
from .planner import PlanPlanner, capability_names
from ..taint import SIDE_EFFECTS

SAFE_REPLAN_TOOLS = frozenset({
    "web_search", "read_url", "read_attachment", "list_windows",
    "list_monitors", "list_audio_devices", "list_transfer_devices",
    "get_clipboard", "read_focused_app_text", "translate_text",
    "android_current_activity", "android_list_apps", "android_ui_dump",
    "android_screenshot", "capture_screen",
})


@dataclass
class ReplanResult:
    nodes: list[PlanNode]
    reason: str = ""


class ModelReplanner:
    """Ask the planner for a replacement fragment after a read-only failure."""

    def __init__(self, *, planner: PlanPlanner,
                 provider: Callable[[], Any | None],
                 tools: Callable[[], Iterable[Mapping[str, Any]]],
                 context: Callable[[], Mapping[str, Any]] | None = None,
                 allowed_tools: Iterable[str] = SAFE_REPLAN_TOOLS,
                 max_nodes: int = 4,
                 allow_side_effects: bool = False,
                 side_effect_tools: Iterable[str] = ()):
        self.planner = planner
        self.provider = provider
        self.tools = tools
        self.context = context or (lambda: {})
        self.allowed_tools = frozenset(str(item) for item in allowed_tools)
        self.max_nodes = max(1, int(max_nodes))
        self.allow_side_effects = bool(allow_side_effects)
        self.side_effect_tools = frozenset(
            str(item) for item in side_effect_tools)

    def __call__(self, node: PlanNode, error: str,
                 run: Any) -> list[PlanNode] | None:
        failed_capability = node.capability
        pre_effect = _pre_effect_failure(error, node)
        allowed = set(self.allowed_tools)
        if (failed_capability not in self.allowed_tools
                and not (self.allow_side_effects and pre_effect)):
            return None
        if failed_capability in SIDE_EFFECTS and not pre_effect:
            return None
        if self.allow_side_effects:
            allowed.update(self.side_effect_tools)
        allowed.discard(failed_capability)
        provider = self.provider()
        if provider is None:
            return None
        original = getattr(run, "plan", None)
        context = dict(self.context() or {})
        context["repair"] = {
            "failed_node": node.id,
            "failed_capability": node.capability,
            "failed_goal": node.goal,
            "error": str(error)[:1000],
            "original_goal": getattr(original, "goal", ""),
            "previous_result": node.result,
            "pre_effect_failure": pre_effect,
            "failed_capability": failed_capability,
        }
        goal = (
            "Repair this failed read-only step with a short replacement plan. "
            f"Failed step: {node.goal}. Error: {error[:500]}. "
            "Use only safe read-only capabilities unless the failure happened "
            "before any effect; do not repeat the failed capability. Return a "
            "complete small task graph whose nodes can replace the failed step.")
        tools = []
        for item in self.tools():
            names = capability_names([item])
            if names and names[0] in allowed:
                tools.append(item)
        try:
            plan = self.planner.plan(goal, provider=provider, tools=tools,
                                     context=context)
        except Exception:
            return None
        nodes = [item for item in plan.nodes
                 if item.capability in allowed
                 and item.capability != failed_capability
                 and item.kind not in (NodeKind.SYNTHESIZE, NodeKind.RESPOND)]
        if not nodes:
            return None
        # Keep the replacement bounded and dependency-orderable.
        while len(nodes) > self.max_nodes:
            nodes.pop()
        for index, item in enumerate(nodes):
            if index == 0:
                item.depends_on = ()
            else:
                item.depends_on = (nodes[index - 1].id,)
            item.status = NodeStatus.PENDING
            item.attempts = 0
            item.result = None
            item.evidence = []
            item.error = ""
            item.started_at = 0.0
            item.finished_at = 0.0
        for item in nodes:
            item.metadata["replan_side_effect"] = bool(
                item.capability in SIDE_EFFECTS)
        return nodes


def _pre_effect_failure(error: str, node: PlanNode) -> bool:
    text = str(error or "").casefold()
    if node.metadata.get("replan_safe") is True:
        return True
    markers = ("not_started", "not executed", "未执行", "未开始",
               "permission", "权限", "requires confirmation", "等待确认",
               "unknown capability", "未知能力", "resource busy",
               "资源正在使用", "budget exhausted", "未启动",
               "没有可用的 adb", "no adb", "adb device", "device unavailable",
               "未连接", "not connected", "no such device")
    return any(marker in text for marker in markers)
