"""The single node-execution protocol used by every plan producer.

``PlanNodeExecutor`` owns WAIT / VERIFY / ACT lifecycle, cancellation checks,
result normalization and postcondition verification.  Concrete bindings
(capability registry, terminal tool port, test doubles) are injected as an
``act`` callable; they are not separate execution engines.

``CapabilityPlanExecutor`` is a thin registry binding over this same
implementation for compatibility with existing composition roots.
"""
from __future__ import annotations

from typing import Any, Callable, Iterable, Mapping

from ..capability import CapabilityRegistry
from .flow import FlowContext, FlowExecutor
from .models import Evidence, NodeKind, NodeStatus, PlanNode
from .runtime import NodeContext, NodeResult

Verifier = Callable[[PlanNode, Any, NodeContext], list[Evidence] | bool | None]
ActHandler = Callable[[PlanNode, NodeContext], NodeResult | Mapping[str, Any]]


class PlanNodeExecutor:
    """Execute a plan node through one injected action port."""

    def __init__(self, act: ActHandler, *, verifier: Verifier | None = None,
                 flow_context: FlowContext | None = None):
        self.act = act
        self.verifier = verifier
        self.flow_context = flow_context

    def __call__(self, node: PlanNode, context: NodeContext) -> NodeResult:
        if node.kind in (NodeKind.BRANCH, NodeKind.LOOP):
            return FlowExecutor(self.flow_context, execute=self.act)(node, context)
        if node.verify and self.verifier is None:
            return NodeResult(False, error="postcondition verifier unavailable")
        if node.kind is NodeKind.WAIT:
            context.check()
            return _apply_verifier(node, NodeResult(True, output={"waited": True}),
                                   context, self.verifier)
        if node.kind is NodeKind.VERIFY and not node.capability:
            outcome = NodeResult(True, output={"verified": True})
            return _apply_verifier(node, outcome, context, self.verifier)
        if not node.capability:
            return NodeResult(False, error=f"{node.id}: no capability")
        context.check()
        try:
            raw = self.act(node, context)
        except Exception as error:
            return NodeResult(False, error=str(error), meta={"uncertain": True})
        outcome = (raw if isinstance(raw, NodeResult)
                   else NodeResult.from_mapping(raw))
        return _apply_verifier(node, outcome, context, self.verifier)


class CapabilityPlanExecutor(PlanNodeExecutor):
    """Bind the node protocol to a ``CapabilityRegistry``."""

    def __init__(self, registry: CapabilityRegistry, *,
                 session_id: str = "", task_id: str = "",
                 confirmed: bool = False,
                 approved_nodes: Iterable[str] = (),
                 approval_guard: Callable[[], bool] | None = None,
                 verifier: Verifier | None = None,
                 flow_context: FlowContext | None = None,
                 flow_tracker: Any | None = None,
                 taint_tracker: Any | None = None,
                 policy_lock: Any | None = None):
        self.registry = registry
        self.session_id = session_id
        self.task_id = task_id
        self.confirmed = confirmed
        self.flow_tracker = flow_tracker
        self.taint_tracker = taint_tracker
        self.policy_lock = policy_lock
        # Approval is a server-side fact, never a field read from plan JSON.
        self.approved_nodes = {str(item) for item in approved_nodes}

        def act(node: PlanNode, context: NodeContext) -> NodeResult:
            arguments = dict(node.arguments)
            if binding := node.text_handoff:
                source = context.run.plan.node_map().get(binding.source_node)
                output = source.result if source and source.status is NodeStatus.DONE else None
                text = output.get("text") if isinstance(output, Mapping) else None
                if not isinstance(text, str) or not text.strip() or len(text) > 120_000:
                    return NodeResult(False, error="source window did not provide usable text")
                arguments["text"] = text
            result = registry.execute(
                node.capability, arguments,
                session_id=self.session_id,
                confirmed=(self.confirmed or node.id in self.approved_nodes),
                authorize=approval_guard if node.id in self.approved_nodes else None,
                cancelled=context.cancelled,
                require_approval=(node.text_handoff is not None or
                                  node.metadata.get("taint_requires_confirmation") is True),
                task_id=self.task_id,
                operation_id=f"plan:{context.run.plan.plan_id}:{node.id}",
                flow=self.flow_tracker,
                taint=self.taint_tracker,
                policy_lock=self.policy_lock,
            )
            evidence: list[Evidence] = []
            for item in result.meta.get("evidence") or []:
                if isinstance(item, Mapping):
                    evidence.append(Evidence.from_dict(item))
            outcome = NodeResult(
                ok=bool(result.ok), output=result.output,
                evidence=evidence, error=result.error,
                retryable=bool(result.meta.get("retryable") or result.meta.get("overloaded")),
                meta=dict(result.meta),
            )
            if result.timed_out and not outcome.meta.get("overloaded"):
                outcome.meta["uncertain"] = True
            if result.requires_confirmation:
                outcome.ok = False
                outcome.meta["requires_confirmation"] = True
                if node.text_handoff:
                    outcome.meta["approval_step"] = {
                        "capability": node.capability, "arguments": arguments,
                        "step_id": node.id}
            return outcome

        super().__init__(act, verifier=verifier, flow_context=flow_context)


def _apply_verifier(node: PlanNode, outcome: NodeResult,
                    context: NodeContext,
                    verifier: Verifier | None) -> NodeResult:
    if (not outcome.ok or any(outcome.meta.get(key) for key in
                             ("uncertain", "paused", "requires_confirmation"))):
        return outcome
    if verifier is None:
        return outcome
    try:
        verified = verifier(node, outcome, context)
        if isinstance(verified, list):
            outcome.evidence.extend(verified)
            if node.verify and not verified:
                outcome.ok = False
                outcome.error = "postcondition evidence unavailable"
        elif hasattr(verified, "ok") and hasattr(verified, "evidence"):
            outcome.evidence.extend(list(verified.evidence))
            if not verified.ok:
                outcome.ok = False
                outcome.error = outcome.error or str(
                    getattr(verified, "reason", "")
                    or "postcondition not satisfied")
        elif verified is False or (verified is None and node.verify):
            outcome.ok = False
            outcome.error = outcome.error or "postcondition not satisfied"
    except Exception as error:
        outcome.ok = False
        outcome.error = f"verification error: {error}"
    if not outcome.ok:
        # Verification follows the effect. A retry would rerun the effect, not
        # just the verification, even if the action port set retryable.
        outcome.retryable = False
    return outcome
