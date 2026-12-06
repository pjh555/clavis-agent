"""Typed plan generation: model JSON -> validated DAG.

Planning has no silent app_task fallback.  If the model cannot produce a valid
typed graph, ``PlanUnavailable`` is raised and the unified turn compiler chooses
a generic AGENT node (still executed by the same PlanRuntime), or the caller
reports a real failure.
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from ..cognitive.base import ModelRequest, ProviderError
from .models import sanitize_execution_metadata


class PlanUnavailable(RuntimeError):
    """The planner could not produce a valid, executable typed plan."""


PLANNER_SYSTEM = (
    "You are Clavis' task planner. Decompose the user's goal into a small typed "
    "task graph. Return JSON only. Use only listed capabilities. Every node must "
    "have a concrete goal, dependencies, resources and a machine-checkable "
    "postcondition when possible. Do not create nodes for hidden UI steps that "
    "a capability already owns; use one ACT node with app_task for an app goal."
)

PLANNER_SCHEMA = {
    "plan_id": "string",
    "goal": "string",
    "deliverable": "answer (omit for action-only requests)",
    "nodes": [{
        "id": "n1",
        "kind": "act|observe|verify|subplan|wait|branch|loop",
        "goal": "short concrete goal",
        "capability": "tool name or empty for verify/wait",
        "arguments": {},
        "depends_on": ["node id"],
        "resources": ["app:wechat", "device:phone", "window:123"],
        "budget": {"max_steps": 12, "max_seconds": 120, "max_tool_calls": 48},
        "verify": [{"kind": "foreground|text|element|media|file|url|custom",
                    "expected": "value", "timeout": 5}],
        "max_attempts": 1,
        "metadata": {
            "branch": "condition/then/else when kind=branch",
            "loop": "body/max_iterations/until when kind=loop",
            "fallback_capability": "optional safe alternative capability"
        },
    }],
}


@dataclass
class PlanPlanner:
    max_nodes: int = 12
    use_model: bool = True
    last_error: str = ""
    semantics: Any = None

    def plan(self, goal: str, *, provider: Any | None = None,
             tools: Iterable[Mapping[str, Any]] | None = None,
             context: Mapping[str, Any] | None = None,
             temperature: float = 0.1) -> "TaskPlan":
        goal = str(goal or "").strip()
        names = capability_names(tools) if tools is not None else None
        if not self.use_model or provider is None:
            raise PlanUnavailable("no model provider for typed planning")
        try:
            prompt = self.prompt(goal, tools=names, context=context)
            # A 12-node schema with dependencies, resources, budgets and
            # postconditions routinely exceeds 900 tokens.  Truncated JSON is
            # indistinguishable from “no plan” and silently degrades to a
            # generic AGENT node, so size the budget from the node limit.
            max_tokens = min(4000, max(1200, 700 + 220 * int(self.max_nodes)))
            requested_model = str((context or {}).get("model") or "").strip()
            active = provider
            bind = getattr(provider, "bind_model", None)
            if requested_model and callable(bind):
                active = bind(requested_model)
            reply = active.complete(ModelRequest(
                messages=[{"role": "user", "content": prompt}],
                system=PLANNER_SYSTEM, max_tokens=max_tokens,
                temperature=float(temperature),
                model=requested_model,
                options={"surface": "task-planner", "thinking": "disabled"},
            ))
            plan = self.parse(getattr(reply, "text", ""), goal=goal,
                              capabilities=names)
            if plan is not None:
                return plan
        except (ProviderError, Exception) as error:
            self.last_error = str(error)[:300]
        raise PlanUnavailable(self.last_error or "planner returned no valid plan")

    def prompt(self, goal: str, *, tools: Iterable[str] | None = None,
               context: Mapping[str, Any] | None = None) -> str:
        context = context if isinstance(context, Mapping) else {}
        if self.semantics is not None and tools is not None:
            tool_text = self.semantics.block(tools)
        else:
            tool_text = ("not specified" if tools is None else
                         "\n".join(f"- {name}" for name in sorted(set(tools)))
                         or "(none)")
        return (
            "Goal:\n" + goal[:4000] + "\n\n"
            "Available capabilities:\n" + tool_text + "\n\n"
            "Environment:\n" + json.dumps(dict(context), ensure_ascii=False,
                                          default=str)[:4000] + "\n\n"
            "Return JSON matching this shape:\n" +
            json.dumps(PLANNER_SCHEMA, ensure_ascii=False, indent=2) +
            "\nRules: max 12 nodes; dependencies must exist; independent app "
            "branches may run in parallel; destructive actions must be one node "
            "with a clear postcondition; do not invent capabilities. "
            "Set deliverable to answer when the user asks for findings, a summary, "
            "a comparison or explanation based on the tool results. Do not add "
            "a node to write the final answer; the host does that. "
            "For branch/loop nodes, put condition/then/else or body/"
            "max_iterations/until in metadata and do not invent capability. "
            "When a node has a safe alternative capability, put its name in "
            "metadata.fallback_capability. "
            "Only if explicitly asked to copy from one known window to another, "
            "use read_focused_app_text with a concrete window_id as a dependency "
            "of office_insert_text with a different concrete window_id. "
            "On the latter set text_handoff to the source node id and omit "
            "arguments.text. Omit text_handoff for all other uses."
        )

    def parse(self, text: str, *, goal: str = "",
              capabilities: Iterable[str] | None = None) -> "TaskPlan | None":
        from .models import TaskPlan

        raw = _extract_json(text)
        if not isinstance(raw, Mapping):
            self.last_error = "planner did not return a JSON object"
            return None
        if "answer_contract" in raw:
            self.last_error = "answer contract is controlled by the requester"
            return None
        plan = TaskPlan.from_dict(raw)
        from .models import NodeKind
        if any(node.kind is NodeKind.SYNTHESIZE for node in plan.nodes):
            self.last_error = "answer synthesis is owned by the host"
            return None
        plan.goal = plan.goal or goal
        plan.plan_id = plan.plan_id or "plan_" + uuid.uuid4().hex[:16]
        # Planner output is untrusted with respect to execution state.
        # Approval, pending calls and checkpoints only come from the runtime.
        plan.metadata = sanitize_execution_metadata(plan.metadata)
        for node in plan.nodes:
            node.metadata = sanitize_execution_metadata(node.metadata)
        errors = plan.validate(capabilities=capabilities, max_nodes=self.max_nodes)
        if errors:
            self.last_error = "; ".join(errors)
            return None
        return plan


def capability_names(tools: Iterable[Mapping[str, Any]] | None) -> list[str]:
    names = []
    for item in tools or ():
        if not isinstance(item, Mapping):
            continue
        function = item.get("function") if isinstance(item.get("function"), Mapping) else item
        name = str(function.get("name") or "").strip()
        if name:
            names.append(name)
    return sorted(set(names))


def _extract_json(text: str) -> Any:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        pass
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw, re.I)
    if fenced:
        try:
            return json.loads(fenced.group(1))
        except ValueError:
            pass
    match = re.search(r"\{[\s\S]*\}", raw)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except ValueError:
        return None
