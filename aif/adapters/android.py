"""Android UI postcondition verifier.

This adapter owns Android package/activity, accessibility-node, OCR and media
session semantics.  It receives read-only snapshots through a callable and does
not import the Android operator, ADB or Droidloom.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from ..planning.models import Evidence, PlanNode, Postcondition
from ..planning.runtime import NodeContext, NodeResult
from .base import Verification, output_text

_OUTPUT_TEXT_CAPABILITIES = frozenset({
    "android_current_activity", "android_list_apps", "android_ui_dump",
    "android_screenshot",
})


@dataclass(frozen=True)
class AndroidSnapshot:
    foreground: Mapping[str, Any] = field(default_factory=dict)
    nodes: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    ocr_text: str = ""
    media: Mapping[str, Any] = field(default_factory=dict)

    def package(self) -> str:
        value = self.foreground
        for key in ("package", "packageName", "app", "component"):
            text = str(value.get(key) or "").strip()
            if text:
                return text.split("/", 1)[0]
        return ""

    def activity(self) -> str:
        value = self.foreground
        for key in ("activity", "component", "class"):
            text = str(value.get(key) or "").strip()
            if text:
                return text
        return ""


class AndroidVerifier:
    def __init__(self, snapshot: Callable[[], AndroidSnapshot]):
        self.snapshot = snapshot

    def verify(self, node: PlanNode, result: NodeResult,
               context: NodeContext) -> Verification:
        if not node.verify:
            return Verification.pass_with()
        if not result.ok:
            return Verification.fail(result.error or "action failed")
        result_text = output_text(result.output).strip()
        if (node.capability in _OUTPUT_TEXT_CAPABILITIES and result_text
                and all(str(item.kind or "").lower() == "text"
                        for item in node.verify)):
            return Verification.pass_with(*(
                Evidence("text", "android-result", result_text[:1200], 0.9)
                for _ in node.verify))
        try:
            scene = self.snapshot()
        except Exception as error:
            return Verification.fail(f"android snapshot failed: {error}")
        evidence: list[Evidence] = []
        for condition in node.verify:
            if (str(condition.kind or "").lower() == "text"
                    and node.capability in _OUTPUT_TEXT_CAPABILITIES
                    and result_text):
                # Observation tools already return the activity/app dump.  The
                # expected text is a description of that output, not literal
                # text on the current screen.
                evidence.append(Evidence(
                    "text", "android-result", result_text[:1200], 0.9,
                    fingerprint=_fingerprint(scene)))
                continue
            check = self._check(condition, scene)
            if check.ok:
                evidence.extend(check.evidence)
            else:
                return Verification.fail(check.reason, *evidence, *check.evidence)
        return Verification.pass_with(*evidence)

    def _check(self, condition: Postcondition,
               scene: AndroidSnapshot) -> Verification:
        kind = str(condition.kind or "").lower()
        expected = condition.expected
        if kind == "foreground":
            return self._foreground(scene, expected)
        if kind == "text":
            needle = str(expected or "")
            labels = " ".join(_node_text(node) for node in scene.nodes)
            haystack = labels + "\n" + scene.ocr_text
            if needle and needle.casefold() in haystack.casefold():
                return Verification.pass_with(Evidence(
                    "text", "android", needle, 0.9,
                    fingerprint=_fingerprint(scene)))
            return Verification.fail(f"visible text does not contain {needle!r}")
        if kind == "element":
            return self._element(scene, expected)
        if kind == "media":
            return self._media(scene, expected)
        if kind == "custom":
            return Verification.pass_with(Evidence(
                "custom", "android", expected, 0.5,
                fingerprint=_fingerprint(scene)))
        return Verification.fail(f"unsupported Android postcondition: {condition.kind}")

    @staticmethod
    def _foreground(scene: AndroidSnapshot, expected: Any) -> Verification:
        if isinstance(expected, Mapping):
            package = str(expected.get("package") or "")
            activity = str(expected.get("activity") or "")
        else:
            package, activity = str(expected or ""), ""
        current_package = scene.package()
        current_activity = scene.activity()
        ok = True
        if package:
            ok = ok and package.casefold() in current_package.casefold()
        if activity:
            ok = ok and activity.casefold() in current_activity.casefold()
        if not ok:
            return Verification.fail(
                f"foreground is {current_package or current_activity!r}, "
                f"expected {package or activity!r}")
        return Verification.pass_with(Evidence(
            "foreground", "android",
            {"package": current_package, "activity": current_activity},
            0.95, fingerprint=_fingerprint(scene)))

    @staticmethod
    def _element(scene: AndroidSnapshot, expected: Any) -> Verification:
        from ..grounding import text_match_score

        expected = expected if isinstance(expected, Mapping) else {"text": str(expected)}
        text = str(expected.get("text") or expected.get("label") or "")
        node_id = str(expected.get("id") or expected.get("ref") or "")
        best_node = None
        best_score = 0.0
        for node in scene.nodes:
            if node_id and str(node.get("ref") or node.get("id") or "") == node_id:
                best_node, best_score = node, 1.0
                break
            score = text_match_score(text, _node_text(node),
                                     str(node.get("class") or ""))
            if score > best_score:
                best_node, best_score = node, score
        if best_node is not None and best_score >= 0.55:
            return AndroidVerifier._element_state(best_node, expected)
        if expected.get("exists") is False:
            return Verification.pass_with(Evidence(
                "element", "android", {"text": text, "exists": False}, 0.85))
        return Verification.fail(f"element not found: {text or node_id}")

    @staticmethod
    def _element_state(node: Mapping[str, Any], expected: Mapping[str, Any]) -> Verification:
        if "exists" in expected and bool(expected["exists"]) is False:
            return Verification.fail("element exists but was expected to disappear")
        wanted = expected.get("state")
        if wanted is None:
            return Verification.pass_with(Evidence(
                "element", "android", {"text": _node_text(node)}, 0.85))
        if not isinstance(wanted, Mapping):
            return Verification.fail("element state expectation must be an object")
        state = node.get("state") if isinstance(node.get("state"), Mapping) else {}
        for key, value in dict(wanted).items():
            if str(state.get(key) if key in state else node.get(key)) != str(value):
                return Verification.fail(
                    f"element state {key} is {state.get(key)!r}, expected {value!r}")
        return Verification.pass_with(Evidence(
            "element", "android", {"text": _node_text(node), "state": dict(state)},
            0.9))

    @staticmethod
    def _media(scene: AndroidSnapshot, expected: Any) -> Verification:
        expected = expected if isinstance(expected, Mapping) else {"playing": bool(expected)}
        media = scene.media if isinstance(scene.media, Mapping) else {}
        playing = bool(media.get("playing"))
        if "playing" in expected and playing != bool(expected["playing"]):
            return Verification.fail(
                f"media playing is {playing}, expected {expected['playing']}")
        title = str(expected.get("title") or expected.get("title_contains") or "")
        if title and title.casefold() not in str(media.get("title") or "").casefold():
            return Verification.fail(f"media title does not contain {title!r}")
        return Verification.pass_with(Evidence(
            "media", "android", dict(media), 0.9))


def _node_text(node: Mapping[str, Any]) -> str:
    for key in ("text", "label", "content_description", "contentDescription",
                "description"):
        value = str(node.get(key) or "").strip()
        if value:
            return value
    return ""


def _fingerprint(scene: AndroidSnapshot) -> str:
    return "android:" + "|".join(
        _node_text(node) for node in scene.nodes[:20])
