"""Pre-execution semantic simulation of plan preconditions and effects."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from .flow import FlowContext, condition_matches
from .models import NodeKind, PlanNode, TaskPlan
from ..capability_semantics import CapabilityRegistrySemantics, CapabilitySemantics


@dataclass
class WorldState:
    facts: set[str] = field(default_factory=set)
    resources: set[str] = field(default_factory=set)
    app: str = ""
    foreground: str = ""
    text: str = ""

    def holds(self, fact: str) -> bool:
        fact = str(fact or "")
        if fact == "app_available":
            return bool(self.app or self.foreground)
        if fact == "screen_observable":
            return bool(self.text or self.foreground or self.app)
        return fact in self.facts


@dataclass(frozen=True)
class SimulationIssue:
    kind: str
    node_id: str
    message: str
    severity: str = "error"

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "node_id": self.node_id,
                "message": self.message, "severity": self.severity}


@dataclass
class SimulationResult:
    ok: bool
    issues: tuple[SimulationIssue, ...] = ()
    final_state: WorldState | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok,
                "issues": [item.as_dict() for item in self.issues],
                "facts": sorted(self.final_state.facts)
                if self.final_state else []}


class CapabilitySimulator:
    def __init__(self, semantics: CapabilityRegistrySemantics | None = None,
                 *, strict: bool = False):
        self.semantics = semantics or CapabilityRegistrySemantics()
        self.strict = strict

    def simulate(self, plan: TaskPlan,
                 state: WorldState | None = None) -> SimulationResult:
        current = state or WorldState()
        issues: list[SimulationIssue] = []
        used_resources: dict[str, str] = {}
        self._nodes(plan.nodes, current, issues, used_resources)
        errors = [item for item in issues if item.severity == "error"]
        return SimulationResult(not errors, tuple(issues), current)

    def _nodes(self, nodes: Iterable[PlanNode], current: WorldState,
               issues: list[SimulationIssue],
               used_resources: dict[str, str]) -> None:
        for node in nodes:
            if node.kind is NodeKind.BRANCH:
                context = FlowContext(
                    text=current.text, foreground=current.foreground,
                    fields={"app": current.app, "facts": current.facts})
                chosen = "then" if condition_matches(
                    node.metadata.get("condition"), context) else "else"
                body = [PlanNode.from_dict(item)
                        for item in node.metadata.get(chosen) or []
                        if isinstance(item, Mapping)]
                self._nodes(body, current, issues, used_resources)
                continue
            if node.kind is NodeKind.LOOP:
                body = [PlanNode.from_dict(item)
                        for item in node.metadata.get("body") or []
                        if isinstance(item, Mapping)]
                max_iterations = max(1, min(20, int(
                    node.metadata.get("max_iterations") or 3)))
                until = node.metadata.get("until")
                for _index in range(max_iterations):
                    self._nodes(body, current, issues, used_resources)
                    context = FlowContext(
                        text=current.text, foreground=current.foreground,
                        fields={"app": current.app, "facts": current.facts})
                    if until and condition_matches(until, context):
                        break
                continue
            if node.kind not in (NodeKind.ACT, NodeKind.VERIFY):
                continue
            entry = (self.semantics.describe(node.capability)
                     if node.capability else None)
            if entry is None:
                if node.capability:
                    issues.append(SimulationIssue(
                        "unknown_capability", node.id,
                        f"没有 {node.capability} 的语义描述", "warning"))
                continue
            for precondition in entry.preconditions:
                if not current.holds(precondition):
                    issues.append(SimulationIssue(
                        "precondition", node.id,
                        f"{entry.name} 需要前置条件 {precondition}",
                        "error" if self.strict else "warning"))
            for resource in entry.resources:
                previous = used_resources.get(resource)
                if (previous and previous != node.id
                        and previous not in node.depends_on):
                    issues.append(SimulationIssue(
                        "resource_conflict", node.id,
                        f"{entry.name} 与 {previous} 同时使用资源 {resource}"))
                used_resources[resource] = node.id
            if entry.side_effect:
                for effect in entry.effects:
                    current.facts.add(effect)
                current.resources.update(entry.resources)

def simulate_plan(plan: TaskPlan, *,
                  semantics: CapabilityRegistrySemantics | None = None,
                  facts: Iterable[str] = (), app: str = "",
                  foreground: str = "", text: str = "",
                  strict: bool = False) -> SimulationResult:
    return CapabilitySimulator(semantics, strict=strict).simulate(
        plan, WorldState(set(facts), app=app, foreground=foreground, text=text))
