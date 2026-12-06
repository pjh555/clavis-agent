"""Linux/Niri desktop postcondition verifier.

The adapter knows window, a11y, URL and file semantics.  It receives read-only
snapshots and never imports Niri, Quickshell or the terminal adapter.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..planning.models import Evidence, PlanNode, Postcondition
from ..planning.runtime import NodeContext, NodeResult
from .base import Verification


@dataclass(frozen=True)
class LinuxSnapshot:
    window: Mapping[str, Any] = field(default_factory=dict)
    a11y_text: str = ""
    url: str = ""
    nodes: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    media: Mapping[str, Any] = field(default_factory=dict)


class LinuxVerifier:
    def __init__(self, snapshot: Callable[[], LinuxSnapshot]):
        self.snapshot = snapshot

    def verify(self, node: PlanNode, result: NodeResult,
               context: NodeContext) -> Verification:
        if not node.verify:
            return Verification.pass_with()
        if not result.ok:
            return Verification.fail(result.error or "action failed")
        try:
            scene = self.snapshot()
        except Exception as error:
            return Verification.fail(f"linux snapshot failed: {error}")
        evidence: list[Evidence] = []
        for condition in node.verify:
            check = self._check(condition, scene)
            if check.ok:
                evidence.extend(check.evidence)
            else:
                return Verification.fail(check.reason, *evidence, *check.evidence)
        return Verification.pass_with(*evidence)

    def _check(self, condition: Postcondition,
               scene: LinuxSnapshot) -> Verification:
        kind = str(condition.kind or "").lower()
        expected = condition.expected
        if kind in ("foreground", "window"):
            return self._window(scene, expected)
        if kind == "text":
            needle = str(expected or "")
            haystack = scene.a11y_text + "\n" + " ".join(
                _node_text(node) for node in scene.nodes)
            if needle and needle.casefold() in haystack.casefold():
                return Verification.pass_with(Evidence(
                    "text", "linux", needle, 0.9, fingerprint=_fingerprint(scene)))
            return Verification.fail(f"visible text does not contain {needle!r}")
        if kind == "url":
            needle = str(expected or "")
            if needle and needle.casefold() in scene.url.casefold():
                return Verification.pass_with(Evidence(
                    "url", "linux", scene.url, 0.95))
            return Verification.fail(
                f"url is {scene.url!r}, expected to contain {needle!r}")
        if kind == "file":
            path = Path(str(expected or "")).expanduser()
            if path.exists():
                return Verification.pass_with(Evidence(
                    "file", "linux", {"path": str(path), "bytes": path.stat().st_size}, 0.95))
            return Verification.fail(f"file does not exist: {path}")
        if kind == "element":
            return self._element(scene, expected)
        if kind == "media":
            return self._media(scene, expected)
        return Verification.fail(f"unsupported Linux postcondition: {condition.kind}")

    @staticmethod
    def _window(scene: LinuxSnapshot, expected: Any) -> Verification:
        expected = expected if isinstance(expected, Mapping) else {"title": str(expected)}
        window = scene.window if isinstance(scene.window, Mapping) else {}
        checks = {
            "title": str(window.get("title") or ""),
            "app_id": str(window.get("app_id") or window.get("appId") or ""),
            "id": str(window.get("id") or ""),
        }
        for key, value in expected.items():
            wanted = str(value or "")
            if not wanted:
                continue
            if key == "focused":
                if bool(window.get("is_focused") or window.get("focused")) != bool(value):
                    return Verification.fail("window focus state mismatch")
                continue
            if wanted.casefold() not in checks.get(key, "").casefold():
                return Verification.fail(
                    f"window {key} is {checks.get(key)!r}, expected {wanted!r}")
        return Verification.pass_with(Evidence(
            "window", "linux", dict(window), 0.95))

    @staticmethod
    def _element(scene: LinuxSnapshot, expected: Any) -> Verification:
        from ..grounding import text_match_score

        expected = expected if isinstance(expected, Mapping) else {"text": str(expected)}
        text = str(expected.get("text") or expected.get("label") or "")
        best_node = None
        best_score = 0.0
        for node in scene.nodes:
            score = text_match_score(text, _node_text(node),
                                     str(node.get("role") or ""))
            if score > best_score:
                best_node, best_score = node, score
        if best_node is not None and best_score >= 0.55:
            if expected.get("exists") is False:
                return Verification.fail("element exists but was expected to disappear")
            state = best_node.get("state") if isinstance(best_node.get("state"), Mapping) else {}
            wanted = expected.get("state")
            if isinstance(wanted, Mapping):
                for key, value in wanted.items():
                    if str(state.get(key) if key in state else best_node.get(key)) != str(value):
                        return Verification.fail(f"element state {key} does not match")
            return Verification.pass_with(Evidence(
                "element", "linux", {"text": _node_text(best_node)}, 0.85))
        if expected.get("exists") is False:
            return Verification.pass_with(Evidence(
                "element", "linux", {"text": text, "exists": False}, 0.8))
        return Verification.fail(f"element not found: {text}")

    @staticmethod
    def _media(scene: LinuxSnapshot, expected: Any) -> Verification:
        expected = expected if isinstance(expected, Mapping) else {"playing": bool(expected)}
        media = scene.media if isinstance(scene.media, Mapping) else {}
        if "playing" in expected and bool(media.get("playing")) != bool(expected["playing"]):
            return Verification.fail("media playing state mismatch")
        title = str(expected.get("title") or expected.get("title_contains") or "")
        if title and title.casefold() not in str(media.get("title") or "").casefold():
            return Verification.fail(f"media title does not contain {title!r}")
        return Verification.pass_with(Evidence("media", "linux", dict(media), 0.9))


def _node_text(node: Mapping[str, Any]) -> str:
    for key in ("text", "label", "name", "description"):
        value = str(node.get(key) or "").strip()
        if value:
            return value
    return ""


def _fingerprint(scene: LinuxSnapshot) -> str:
    return "linux:" + "|".join(_node_text(node) for node in scene.nodes[:20])
