"""Compile every turn into one executable ``TaskPlan``.

There is no second execution architecture for chat, direct commands and
multi-step tasks.  The compiler only decides the *shape* of the turn graph:

* deterministic commands become ACT nodes;
* conversation becomes a RESPOND node;
* open-ended work becomes an AGENT node when no validated typed DAG exists.

All shapes are executed by ``PlanRuntime`` and the same node executor.
"""
from __future__ import annotations

import re
import uuid
from typing import Any, Iterable, Mapping

from ..desktop.targets import needs_tree
from ..planning import Budget, NodeKind, PlanNode, Postcondition, TaskPlan
from ..planning.planner import capability_names
from ..protocol import ActionPlan, Intent, IntentKind
from .long_task import TaskChecklist

_RESEARCH_TOOLS = frozenset({"web_search", "read_url", "read_attachment", "get_url"})
_CURRENT_ANDROID = re.compile(
    r"当前(?:应用|activity)|前台|foreground|current app", re.I)
_WINDOW_LIST = re.compile(
    r"(?:列出|查看|显示).{0,8}(?:当前)?(?:打开|已打开)?的?窗口|窗口列表",
    re.I)
_ANDROID_INVENTORY = re.compile(
    r"(?:安卓|android|手机).*(?:已安装|安装列表|installed)|"
    r"(?:已安装|安装列表|installed).*(?:安卓|android|手机)",
    re.I)


class TurnPlanCompiler:
    """Build one plan for a turn without branching into separate runtimes."""

    def __init__(self, *, max_nodes: int = 12,
                 max_steps: int = 32, max_seconds: float = 300.0):
        self.max_nodes = max(1, int(max_nodes))
        self.max_steps = max(1, int(max_steps))
        self.max_seconds = max(1.0, float(max_seconds))
        self.last_error = ""

    def compile(self, *, goal: str, intent: Intent,
                action_plan: ActionPlan, prepared: list[dict],
                force_model: bool,
                planning: Any | None = None,
                provider: Any | None = None,
                tools: Iterable[Mapping[str, Any]] | None = None,
                context: Mapping[str, Any] | None = None,
                use_planner: bool = True) -> TaskPlan:
        goal = str(goal or "").strip()
        if needs_tree(goal):
            return self.agent(goal)
        direct = bool(action_plan.steps) and bool(action_plan.direct)
        multi_clause = len(TaskChecklist.from_goal(goal).items) > 1
        windows = (self.list_windows(goal, tools)
                   if not multi_clause else None)
        if windows is not None:
            return windows
        if intent.kind in (IntentKind.CHAT, IntentKind.UNKNOWN) and not intent.needs_plan:
            # Conversation is still a plan node; it owns its tool loop and does
            # not spend a separate model call on a planner first.
            return self.conversation(goal)
        if direct and not prepared and not force_model and not multi_clause:
            return self.from_action_plan(goal, action_plan)
        inventory = self.android_inventory(goal, intent, tools)
        if inventory is not None:
            return inventory
        android = (self.android_activity(goal, intent, tools)
                   if not multi_clause else None)
        if android is not None:
            return android
        reason = ""
        if planning is not None and use_planner:
            try:
                candidate = planning.plan(
                    goal, provider=provider, tools=tools, context=context)
                if self._usable(candidate, tools):
                    plan = candidate.fresh_copy()
                    plan.goal = goal
                    if self._requires_answer(plan):
                        if len(plan.nodes) >= self.max_nodes:
                            return self.agent(goal, reason="no room for answer synthesis")
                        self._add_answer(plan)
                    return plan
                reason = "planner candidate failed validation"
            except Exception as error:
                reason = str(error)[:300]
                self.last_error = reason
        if direct and not prepared and not force_model and not multi_clause:
            return self.from_action_plan(goal, action_plan)
        return self.agent(goal, reason=reason)

    @staticmethod
    def _requires_answer(plan: TaskPlan) -> bool:
        capabilities = {node.capability for node in plan.nodes if node.capability}
        return plan.deliverable == "answer" or bool(
            capabilities and capabilities <= _RESEARCH_TOOLS)

    @staticmethod
    def _add_answer(plan: TaskPlan) -> None:
        node_id = "answer"
        used = set(plan.node_map())
        while node_id in used:
            node_id += "_"
        plan.deliverable = "answer"
        plan.nodes.append(PlanNode(node_id, "Answer the original request using the results",
                                   kind=NodeKind.SYNTHESIZE,
                                   depends_on=tuple(node.id for node in plan.nodes),
                                   budget=Budget(max_steps=1, max_seconds=60)))

    def list_windows(self, goal: str,
                     tools: Iterable[Mapping[str, Any]] | None
                     ) -> TaskPlan | None:
        if not _WINDOW_LIST.search(goal):
            return None
        if "list_windows" not in capability_names(tools):
            return None
        return TaskPlan(
            plan_id=self._new_id(), goal=goal, deliverable="answer",
            metadata={"planner": "turn-compiler", "shape": "list-windows"},
            nodes=[
                PlanNode(
                    id="windows", goal="列出当前打开的窗口",
                    kind=NodeKind.OBSERVE, capability="list_windows",
                    resources=("desktop",),
                    budget=Budget(max_steps=2, max_seconds=30)),
                PlanNode(
                    id="answer", goal="Answer the original request using the results",
                    kind=NodeKind.SYNTHESIZE, depends_on=("windows",),
                    budget=Budget(max_steps=1, max_seconds=60)),
            ],
        )

    def android_inventory(self, goal: str, intent: Intent,
                          tools: Iterable[Mapping[str, Any]] | None
                          ) -> TaskPlan | None:
        """Route Android foreground-vs-installed comparisons deterministically."""
        if intent.kind is not IntentKind.ANDROID_ACTION:
            return None
        if not _ANDROID_INVENTORY.search(goal):
            return None
        names = set(capability_names(tools))
        if not {"android_current_activity", "android_list_apps"} <= names:
            return None
        return TaskPlan(
            plan_id=self._new_id(), goal=goal, deliverable="answer",
            metadata={"planner": "turn-compiler", "shape": "android-inventory"},
            nodes=[
                PlanNode(
                    id="activity", goal="读取安卓当前前台 Activity",
                    kind=NodeKind.OBSERVE,
                    capability="android_current_activity",
                    resources=("android",),
                    budget=Budget(max_steps=2, max_seconds=30),
                    verify=(Postcondition("text", "foreground activity"),),
                    metadata={"platform": "android"}),
                PlanNode(
                    id="apps", goal="列出安卓已安装应用",
                    kind=NodeKind.OBSERVE,
                    capability="android_list_apps",
                    resources=("android",),
                    budget=Budget(max_steps=2, max_seconds=30),
                    verify=(Postcondition("text", "android apps"),),
                    metadata={"platform": "android"}),
                PlanNode(
                    id="answer", goal="Answer the original request using the results",
                    kind=NodeKind.SYNTHESIZE,
                    depends_on=("activity", "apps"),
                    budget=Budget(max_steps=1, max_seconds=60)),
            ],
        )

    def android_activity(self, goal: str, intent: Intent,
                         tools: Iterable[Mapping[str, Any]] | None) -> TaskPlan | None:
        """Route a current-foreground inspection without a planner call."""
        if intent.kind is not IntentKind.ANDROID_ACTION:
            return None
        if str(intent.slots.get("action") or "") != "inspect":
            return None
        if not _CURRENT_ANDROID.search(goal):
            return None
        if "android_current_activity" not in capability_names(tools):
            return None
        return TaskPlan(
            plan_id=self._new_id(), goal=goal, deliverable="answer",
            metadata={"planner": "turn-compiler", "shape": "android-activity"},
            nodes=[
                PlanNode(
                    id="activity", goal="读取安卓当前前台 Activity",
                    kind=NodeKind.OBSERVE,
                    capability="android_current_activity",
                    resources=("android",),
                    budget=Budget(max_steps=2, max_seconds=30),
                    verify=(Postcondition("text", "foreground activity"),),
                    metadata={"platform": "android"}),
                PlanNode(
                    id="answer", goal="Answer the original request using the results",
                    kind=NodeKind.SYNTHESIZE, depends_on=("activity",),
                    budget=Budget(max_steps=1, max_seconds=60)),
            ],
        )

    def _new_id(self) -> str:
        return "turn_" + uuid.uuid4().hex[:16]

    def conversation(self, goal: str) -> TaskPlan:
        return TaskPlan(
            plan_id=self._new_id(),
            goal=goal,
            metadata={"planner": "turn-compiler", "shape": "conversation"},
            nodes=[PlanNode(
                id="respond", goal=goal, kind=NodeKind.RESPOND,
                arguments={"goal": goal},
                resources=("conversation",),
                budget=Budget(max_steps=self.max_steps,
                              max_seconds=self.max_seconds),
            )],
        )

    def agent(self, goal: str, *, reason: str = "") -> TaskPlan:
        return TaskPlan(
            plan_id=self._new_id(),
            goal=goal,
            metadata={"planner": "turn-compiler", "shape": "agent",
                      "planner_error": reason},
            nodes=[PlanNode(
                id="agent", goal=goal, kind=NodeKind.AGENT,
                arguments={"goal": goal},
                resources=("agent",),
                budget=Budget(max_steps=self.max_steps,
                              max_seconds=self.max_seconds),
            )],
        )

    def from_action_plan(self, goal: str, action_plan: ActionPlan) -> TaskPlan:
        from ..planning.action_adapter import action_plan_to_task_plan
        plan = action_plan_to_task_plan(
            action_plan, goal=goal, task_id=action_plan.task_id,
            node_prefix="n", sequential=True,
            max_steps=self.max_steps, max_seconds=self.max_seconds)
        plan.plan_id = self._new_id()
        plan.metadata.update({"planner": "turn-compiler", "shape": "direct"})
        return plan

    def _usable(self, plan: Any, tools: Iterable[Mapping[str, Any]] | None) -> bool:
        if not isinstance(plan, TaskPlan) or not plan.nodes:
            return False
        if plan.answer_contract:
            return False
        if len(plan.nodes) > self.max_nodes:
            return False
        for node in plan.nodes:
            if node.kind in (NodeKind.RESPOND, NodeKind.AGENT,
                             NodeKind.SUBPLAN, NodeKind.SYNTHESIZE):
                return False  # These need a host binding, not a model proposal.
            if node.kind is NodeKind.OBSERVE and not node.capability:
                return False
        names = capability_names(tools) if tools is not None else None
        return not plan.validate(max_nodes=self.max_nodes, capabilities=names)
