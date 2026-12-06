"""Platform adapters for plan verification.

The planning core only knows ``Postcondition`` / ``Evidence`` / ``NodeResult``.
Android and Linux desktop details live here behind injected snapshot callables,
so ``aif.planning`` never imports a platform module, QML or the terminal layer.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Protocol

from ..planning.models import Evidence, PlanNode
from ..planning.runtime import NodeContext, NodeResult


@dataclass(frozen=True)
class Verification:
    ok: bool
    evidence: tuple[Evidence, ...] = ()
    reason: str = ""

    @classmethod
    def pass_with(cls, *evidence: Evidence) -> "Verification":
        return cls(True, tuple(evidence))

    @classmethod
    def fail(cls, reason: str, *evidence: Evidence) -> "Verification":
        return cls(False, tuple(evidence), reason)


class PostconditionVerifier(Protocol):
    def verify(self, node: PlanNode, result: NodeResult,
               context: NodeContext) -> Verification: ...


class GenericVerifier:
    """Fallback verifier for non-platform capabilities.

    It validates the action result and any text/foreground postcondition that
    can be checked from the returned output.
    """

    def verify(self, node: PlanNode, result: NodeResult,
               context: NodeContext) -> Verification:
        if not result.ok:
            return Verification.fail(result.error or "action failed")
        output = result.output
        for post in node.verify:
            expected = post.expected
            if post.kind == "text":
                # For generic capabilities the expected value may describe the
                # source (e.g. translation input); require usable output rather
                # than a literal substring.  List/string outputs (search
                # results, activity dumps) are valid text too.
                text = output_text(output)
                if not text.strip():
                    return Verification.fail("text output missing")
            elif post.kind == "foreground" and expected is not None:
                if isinstance(output, Mapping):
                    actual = str(output.get("foreground") or output.get("app")
                                 or output.get("package") or "")
                else:
                    actual = ""
                actual = actual or output_text(output)
                if str(expected).casefold() not in actual.casefold():
                    return Verification.fail("expected foreground not found")
        return Verification.pass_with()


def output_text(value: Any) -> str:
    if isinstance(value, Mapping):
        return " ".join(f"{key} {output_text(item)}"
                        for key, item in value.items())
    if isinstance(value, (list, tuple, set)):
        return " ".join(output_text(item) for item in value)
    return str(value or "")


class CompositeVerifier:
    """Dispatch one plan node to the adapter named by its metadata/resources."""

    def __init__(self, verifiers: Mapping[str, PostconditionVerifier],
                 default: PostconditionVerifier | None = None):
        self.verifiers = dict(verifiers)
        self.default = default

    def verify(self, node: PlanNode, result: NodeResult,
               context: NodeContext) -> Verification:
        verifier = self.verifiers.get(_platform_of(node)) or self.default
        if verifier is None:
            if node.verify:
                return Verification.fail("postcondition verifier unavailable for this platform")
            return Verification.pass_with()
        return verifier.verify(node, result, context)


def _platform_of(node: PlanNode) -> str:
    value = str(node.metadata.get("platform") or "").strip().lower()
    if value:
        return value
    for resource in node.resources:
        text = str(resource).lower()
        if text.startswith("device:android") or text.startswith("android:"):
            return "android"
        if text.startswith("device:linux") or text.startswith("linux:"):
            return "linux"
    return ""
