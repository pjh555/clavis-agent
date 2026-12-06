"""Native BRANCH/LOOP plan nodes.

Flow nodes embed their body as serialized typed nodes in metadata.  The
executor runs the body through the same PlanRuntime and execute callback, so
nested flow keeps the normal validation, budgets, evidence and approval rules.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from .models import NodeKind, NodeStatus, PlanNode, TaskPlan
from .runtime import NodeContext, NodeResult, PlanRuntime


@dataclass
class FlowContext:
    text: str = ""
    foreground: str = ""
    fields: dict[str, Any] = field(default_factory=dict)


def condition_matches(spec: Mapping[str, Any] | None, context: FlowContext) -> bool:
    spec = spec if isinstance(spec, Mapping) else {}
    kind = str(spec.get("kind") or "always")
    expected = spec.get("expected")
    if kind == "always":
        return True
    if kind == "text":
        return str(expected or "").casefold() in context.text.casefold()
    if kind == "text_absent":
        return str(expected or "").casefold() not in context.text.casefold()
    if kind == "foreground":
        return str(expected or "").casefold() in context.foreground.casefold()
    if kind == "field":
        actual = context.fields.get(str(spec.get("name") or ""))
        return str(actual).casefold() == str(expected or "").casefold()
    if kind == "not":
        return not condition_matches(spec.get("condition"), context)
    if kind == "all":
        return all(condition_matches(item, context)
                   for item in spec.get("conditions") or [])
    if kind == "any":
        return any(condition_matches(item, context)
                   for item in spec.get("conditions") or [])
    return False


def _subplan(name: str, raw_nodes: Any) -> TaskPlan:
    nodes = [PlanNode.from_dict(item) for item in raw_nodes or []
             if isinstance(item, Mapping)]
    return TaskPlan(plan_id="flow_" + name, goal=name, nodes=nodes,
                    metadata={"flow": name})


class FlowExecutor:
    def __init__(self, context: FlowContext | None = None, *,
                 execute: Callable[[Any, Any], Any] | None = None,
                 max_workers: int = 1):
        self.context = context or FlowContext()
        self.execute = execute
        self.max_workers = max(1, int(max_workers))

    def __call__(self, node: PlanNode, context: NodeContext) -> NodeResult:
        if node.kind is NodeKind.BRANCH:
            chosen = condition_matches(node.metadata.get("condition"), self.context)
            key = "then" if chosen else "else"
            body = node.metadata.get(key) or []
            if not body:
                return NodeResult(True, output={"branch": key, "skipped": True})
            run = self._run(node.id + ":" + key, body, context)
            return NodeResult(
                run.status.value == "succeeded",
                output={"branch": key, "run": run.as_dict()},
                error=run.error,
                meta={"flow": key})
        if node.kind is NodeKind.LOOP:
            body = node.metadata.get("body") or []
            max_iterations = max(1, min(20, int(node.metadata.get("max_iterations") or 3)))
            until = node.metadata.get("until")
            runs = []
            for index in range(max_iterations):
                run = self._run(f"{node.id}:iter{index + 1}", body, context)
                runs.append(run.as_dict())
                if run.status.value != "succeeded":
                    return NodeResult(False, output={"iterations": runs},
                                      error=run.error or "loop body failed",
                                      meta={"flow": "loop"})
                if until and condition_matches(until, self.context):
                    break
            return NodeResult(True, output={"iterations": runs},
                              meta={"flow": "loop"})
        return NodeResult(False, error=f"{node.id}: flow executor cannot run {node.kind}")

    def _run(self, name: str, body: Any, context: NodeContext):
        plan = _subplan(name, body)
        # Body nodes have no outer plan to lean on; run with the same execute
        # callback and a fresh nested runtime.
        if not callable(self.execute):
            raise RuntimeError("flow execute callback missing")
        runtime = PlanRuntime(max_workers=self.max_workers)
        return runtime.run(plan, self.execute)
