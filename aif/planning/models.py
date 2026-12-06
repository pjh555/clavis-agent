"""Typed task-plan model for the Agent planning runtime.

This is deliberately separate from the prompt-shaped ``ActionPlan``: a
``TaskPlan`` is a validated DAG of typed nodes with explicit resources,
budgets, postconditions and evidence.  The cognitive engine may *produce* a
plan, but execution and recovery are owned by :mod:`aif.planning.runtime`.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Mapping

MAX_PLAN_NODES = 12

# Execution state must never travel with a reusable plan.  These keys are
# produced by the runtime (approval, pause, resume, journal) and must only be
# trusted when they come from the server-side execution path.
EXECUTION_METADATA_KEYS = frozenset({
    "confirmed",
    "pending_call",
    "approval",
    "approval_step",
    "checkpoint",
    "paused",
    "pause_reason",
    "uncertain",
    "retryable",
    "previous_status",
    "partial",
    "agent",
    "approved_resume",
    "budget_exceeded",
    "interrupted_by_pause",
    "operation_id",
    "replayed",
    "journal_error",
    "requires_confirmation",
    "escalated_approvals",
})


def sanitize_execution_metadata(metadata: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return only durable semantics from plan/node metadata.

    Planner output, memory templates and API-provided plans are all untrusted
    with respect to approval state.  Keeping ``confirmed``/``pending_call`` or a
    previous checkpoint there would let a plan bypass the approval boundary or
    replay an old conversation.
    """
    if not isinstance(metadata, Mapping):
        return {}
    return {str(key): value for key, value in metadata.items()
            if str(key) not in EXECUTION_METADATA_KEYS}


class NodeKind(str, Enum):
    OBSERVE = "observe"
    RESPOND = "respond"
    AGENT = "agent"
    ACT = "act"
    VERIFY = "verify"
    SUBPLAN = "subplan"
    WAIT = "wait"
    SYNTHESIZE = "synthesize"
    BRANCH = "branch"
    LOOP = "loop"


class NodeStatus(str, Enum):
    PENDING = "pending"
    READY = "ready"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    PAUSED = "paused"
    VERIFYING = "verifying"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    UNCERTAIN = "uncertain"


class PlanStatus(str, Enum):
    CREATED = "created"
    RUNNING = "running"
    PAUSED = "paused"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True)
class Budget:
    max_steps: int = 12
    max_seconds: float = 120.0
    max_tool_calls: int = 48

    @classmethod
    def from_dict(cls, value: Mapping[str, Any] | None) -> "Budget":
        value = value if isinstance(value, Mapping) else {}
        return cls(
            max_steps=max(1, int(value.get("max_steps") or 12)),
            max_seconds=max(1.0, float(value.get("max_seconds") or 120)),
            max_tool_calls=max(1, int(value.get("max_tool_calls") or 48)),
        )

    def as_dict(self) -> dict[str, Any]:
        return {"max_steps": self.max_steps, "max_seconds": self.max_seconds,
                "max_tool_calls": self.max_tool_calls}


@dataclass(frozen=True)
class Postcondition:
    """A machine-checkable expectation for one node."""

    kind: str                 # foreground | text | element | media | file | url | custom
    expected: Any = None
    timeout: float = 5.0
    description: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "expected": self.expected,
                "timeout": self.timeout, "description": self.description}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any] | str) -> "Postcondition":
        if isinstance(value, str):
            return cls(kind=value)
        value = value if isinstance(value, Mapping) else {}
        return cls(
            kind=str(value.get("kind") or "custom"),
            expected=value.get("expected"),
            timeout=max(0.1, float(value.get("timeout") or 5.0)),
            description=str(value.get("description") or ""),
        )


@dataclass(frozen=True)
class Evidence:
    kind: str
    source: str
    value: Any = None
    confidence: float = 1.0
    ts: float = field(default_factory=time.time)
    screenshot: str = ""
    fingerprint: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "source": self.source, "value": self.value,
                "confidence": round(float(self.confidence), 3),
                "ts": self.ts, "screenshot": self.screenshot,
                "fingerprint": self.fingerprint}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Evidence":
        value = value if isinstance(value, Mapping) else {}
        return cls(
            kind=str(value.get("kind") or "custom"),
            source=str(value.get("source") or ""),
            value=value.get("value"),
            confidence=float(value.get("confidence") or 1.0),
            ts=float(value.get("ts") or time.time()),
            screenshot=str(value.get("screenshot") or ""),
            fingerprint=str(value.get("fingerprint") or ""),
        )


@dataclass(frozen=True)
class TextHandoff:
    """Release one upstream window's text to an explicit Office target."""
    source_node: str


@dataclass
class PlanNode:
    id: str
    goal: str
    kind: NodeKind = NodeKind.ACT
    capability: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    depends_on: tuple[str, ...] = ()
    resources: tuple[str, ...] = ()
    budget: Budget = field(default_factory=Budget)
    verify: tuple[Postcondition, ...] = ()
    max_attempts: int = 1
    metadata: dict[str, Any] = field(default_factory=dict)
    status: NodeStatus = NodeStatus.PENDING
    attempts: int = 0
    result: Any = None
    evidence: list[Evidence] = field(default_factory=list)
    error: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    text_handoff: TextHandoff | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "goal": self.goal,
            "kind": self.kind.value if isinstance(self.kind, NodeKind) else str(self.kind),
            "capability": self.capability, "arguments": dict(self.arguments),
            "depends_on": list(self.depends_on), "resources": list(self.resources),
            "budget": self.budget.as_dict(),
            "verify": [item.as_dict() for item in self.verify],
            "max_attempts": self.max_attempts, "metadata": dict(self.metadata),
            "status": self.status.value if isinstance(self.status, NodeStatus) else str(self.status),
            "attempts": self.attempts, "result": self.result,
            "evidence": [item.as_dict() for item in self.evidence],
            "error": self.error, "started_at": self.started_at,
            "finished_at": self.finished_at,
            **({"text_handoff": self.text_handoff.source_node} if self.text_handoff else {}),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "PlanNode":
        value = value if isinstance(value, Mapping) else {}
        try:
            kind = NodeKind(str(value.get("kind") or "act"))
        except ValueError:
            kind = NodeKind.ACT
        try:
            status = NodeStatus(str(value.get("status") or "pending"))
        except ValueError:
            status = NodeStatus.PENDING
        return cls(
            id=str(value.get("id") or ""),
            goal=str(value.get("goal") or ""),
            kind=kind,
            capability=str(value.get("capability") or ""),
            arguments=dict(value.get("arguments") or {}),
            depends_on=tuple(str(item) for item in value.get("depends_on") or []),
            resources=tuple(str(item) for item in value.get("resources") or []),
            budget=Budget.from_dict(value.get("budget")),
            verify=tuple(Postcondition.from_dict(item)
                         for item in value.get("verify") or []),
            max_attempts=max(1, int(value.get("max_attempts") or 1)),
            metadata=dict(value.get("metadata") or {}),
            status=status,
            attempts=int(value.get("attempts") or 0),
            result=value.get("result"),
            evidence=[Evidence.from_dict(item) for item in value.get("evidence") or []
                      if isinstance(item, Mapping)],
            error=str(value.get("error") or ""),
            started_at=float(value.get("started_at") or 0.0),
            finished_at=float(value.get("finished_at") or 0.0),
            text_handoff=(TextHandoff(str(value["text_handoff"]))
                          if "text_handoff" in value else None),
        )


@dataclass
class TaskPlan:
    plan_id: str
    goal: str
    nodes: list[PlanNode] = field(default_factory=list)
    task_id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    deliverable: str = ""
    answer_contract: dict[str, Any] = field(default_factory=dict)

    def accepts_failed_dependencies(self, node: PlanNode) -> bool:
        return bool(self.answer_contract) and node.kind is NodeKind.SYNTHESIZE

    def node_map(self) -> dict[str, PlanNode]:
        return {node.id: node for node in self.nodes}

    def fresh_copy(self, *, plan_id: str = "",
                   task_id: str | None = None) -> "TaskPlan":
        """Return a runnable copy with a new execution identity.

        Reusing a plan object across turns is unsafe: ``plan_id`` keys the plan
        store and the capability journal, and node results/attempts belong to
        the previous run.  Memory templates and model candidates must always
        pass through this method before execution.
        """
        clone = TaskPlan.from_dict(self.as_dict())
        clone.plan_id = str(plan_id or "plan_" + uuid.uuid4().hex[:16])
        clone.task_id = self.task_id if task_id is None else str(task_id)
        clone.metadata = sanitize_execution_metadata(clone.metadata)
        for node in clone.nodes:
            node.status = NodeStatus.PENDING
            node.attempts = 0
            node.result = None
            node.evidence = []
            node.error = ""
            node.started_at = 0.0
            node.finished_at = 0.0
            node.metadata = sanitize_execution_metadata(node.metadata)
        return clone

    def validate(self, *, capabilities: Iterable[str] | None = None,
                 max_nodes: int = MAX_PLAN_NODES) -> list[str]:
        errors: list[str] = []
        if self.deliverable not in ("", "answer"):
            errors.append("unsupported plan deliverable")
        if self.answer_contract:
            finalizers = [node for node in self.nodes if node.kind is NodeKind.SYNTHESIZE]
            sources = [node for node in self.nodes if node.kind is not NodeKind.SYNTHESIZE]
            if (self.deliverable != "answer" or len(finalizers) != 1
                    or set(finalizers[0].depends_on) != {node.id for node in sources}
                    or any(node.kind is not NodeKind.ACT or node.capability not in
                           {"read_attachment", "read_url"} or node.depends_on for node in sources)):
                errors.append("answer contract requires read-only sources and one finalizer")
        if not self.nodes:
            errors.append("plan has no nodes")
        if len(self.nodes) > max_nodes:
            errors.append(f"too many nodes: {len(self.nodes)} > {max_nodes}")
        known = set(capabilities) if capabilities is not None else None
        by_id: dict[str, PlanNode] = {}
        for node in self.nodes:
            if not node.id:
                errors.append("node id is required")
                continue
            if node.id in by_id:
                errors.append(f"duplicate node id: {node.id}")
            by_id[node.id] = node
            if node.kind is NodeKind.ACT and not node.capability:
                errors.append(f"{node.id}: ACT node needs a capability")
            if node.kind is NodeKind.VERIFY and not node.capability and not node.verify:
                errors.append(f"{node.id}: VERIFY node needs a capability or postcondition")
            if node.kind is NodeKind.BRANCH:
                bodies = [node.metadata.get("then") or [],
                          node.metadata.get("else") or []]
                if not any(bodies):
                    errors.append(f"{node.id}: BRANCH needs then/else body")
                for body in bodies:
                    errors.extend(_flow_body_errors(node.id, body))
            if node.kind is NodeKind.LOOP:
                body = node.metadata.get("body") or []
                if not body:
                    errors.append(f"{node.id}: LOOP needs a body")
                errors.extend(_flow_body_errors(node.id, body))
            if known is not None and node.capability and node.capability not in known:
                errors.append(f"{node.id}: unknown capability {node.capability}")
            if node.max_attempts < 1:
                errors.append(f"{node.id}: max_attempts must be >= 1")
        for node in self.nodes:
            if binding := node.text_handoff:
                producer = by_id.get(binding.source_node)
                source = _window_id(producer.arguments) if producer else ""
                target = _window_id(node.arguments)
                if (node.capability != "office_insert_text" or not producer
                        or producer.capability != "read_focused_app_text"
                        or binding.source_node not in node.depends_on
                        or not source or not target or source == target
                        or "text" in node.arguments):
                    errors.append(f"{node.id}: handoff requires a source dependency "
                                  "and two distinct explicit window ids, without literal text")
            for dependency in node.depends_on:
                if dependency not in by_id:
                    errors.append(f"{node.id}: missing dependency {dependency}")
                if dependency == node.id:
                    errors.append(f"{node.id}: depends on itself")
        errors.extend(_cycle_errors(self.nodes))
        return _dedupe(errors)

    def ready_nodes(self) -> list[PlanNode]:
        by_id = self.node_map()
        ready = []
        for node in self.nodes:
            if node.status is not NodeStatus.PENDING:
                continue
            deps = [by_id.get(item) for item in node.depends_on]
            settled = ({NodeStatus.DONE, NodeStatus.FAILED, NodeStatus.SKIPPED}
                       if self.accepts_failed_dependencies(node) else {NodeStatus.DONE})
            if all(dep is not None and dep.status in settled for dep in deps):
                ready.append(node)
        return ready

    def as_dict(self) -> dict[str, Any]:
        return {"plan_id": self.plan_id, "task_id": self.task_id,
                "goal": self.goal, "metadata": dict(self.metadata),
                **({"deliverable": self.deliverable} if self.deliverable else {}),
                **({"answer_contract": self.answer_contract} if self.answer_contract else {}),
                "nodes": [node.as_dict() for node in self.nodes]}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "TaskPlan":
        value = value if isinstance(value, Mapping) else {}
        return cls(
            plan_id=str(value.get("plan_id") or ""),
            goal=str(value.get("goal") or ""),
            task_id=str(value.get("task_id") or ""),
            metadata=dict(value.get("metadata") or {}),
            deliverable=str(value.get("deliverable") or ""),
            answer_contract=(dict(value["answer_contract"])
                             if isinstance(value.get("answer_contract"), Mapping) else {}),
            nodes=[PlanNode.from_dict(item) for item in value.get("nodes") or []
                   if isinstance(item, Mapping)],
        )


def _window_id(arguments: Mapping[str, Any]) -> str:
    value = arguments.get("window_id")
    if (type(value) in (int, str) and str(value).isascii()
            and str(value).isdecimal() and len(str(value)) <= 20):
        return str(int(value)) if int(value) > 0 else ""
    return ""


def _cycle_errors(nodes: list[PlanNode]) -> list[str]:
    graph = {node.id: [dep for dep in node.depends_on if dep in {n.id for n in nodes}]
             for node in nodes}
    visiting: set[str] = set()
    visited: set[str] = set()
    errors: list[str] = []

    def visit(node_id: str) -> None:
        if node_id in visited:
            return
        if node_id in visiting:
            errors.append(f"dependency cycle at {node_id}")
            return
        visiting.add(node_id)
        for dependency in graph.get(node_id, ()):
            visit(dependency)
        visiting.discard(node_id)
        visited.add(node_id)

    for node in nodes:
        visit(node.id)
    return errors


def _dedupe(values: Iterable[str]) -> list[str]:
    seen = set()
    out = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


# Unified vocabulary for the Agent runtime.  The executable graph is still the
# typed TaskPlan; new code should refer to TaskGraph/GraphNode and treat
# ActionPlan/TaskChecklist as compatibility compilers.
TaskGraph = TaskPlan
GraphNode = PlanNode


def _flow_body_errors(parent: str, body: Any) -> list[str]:
    errors = []
    if not isinstance(body, list):
        return [f"{parent}: flow body must be a list"]
    for index, raw in enumerate(body):
        if not isinstance(raw, Mapping):
            errors.append(f"{parent}: flow body item {index} must be an object")
            continue
        try:
            child = PlanNode.from_dict(raw)
        except Exception as error:
            errors.append(f"{parent}: invalid flow node {index}: {error}")
            continue
        if child.kind is NodeKind.ACT and not child.capability:
            errors.append(f"{parent}: flow node {child.id} ACT needs capability")
    return errors
