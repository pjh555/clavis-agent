"""Capability-specific probes for reconciling effects without a verifier."""
from __future__ import annotations

from typing import Any, Callable, Mapping

Probe = Callable[[Any, str, Any, Any], Any]


class ProbeReconciler:
    def __init__(self, probes: Mapping[str, Probe] | None = None,
                 fallback: Any | None = None):
        self.probes = dict(probes or {})
        self.fallback = fallback

    def __call__(self, node: Any, error: str, run: Any, context: Any):
        probe = self.probes.get(str(getattr(node, "capability", "") or ""))
        if probe is not None:
            try:
                value = probe(node, error, run, context)
            except Exception:
                value = None
            if isinstance(value, str) and value not in ("unknown", ""):
                return value
            if isinstance(value, Mapping) and value.get("status") not in (
                    None, "", "unknown"):
                return value
        if self.fallback is not None:
            return self.fallback(node, error, run, context)
        return "unknown"


def clipboard_probe(read_clipboard: Callable[[], Any],
                    get_arguments: Callable[[Any], Mapping[str, Any]] | None = None
                    ) -> Probe:
    """Verify a clipboard write by reading the clipboard back."""
    def probe(node: Any, error: str, run: Any, context: Any):
        arguments = (get_arguments(node) if get_arguments is not None
                     else getattr(node, "arguments", {}) or {})
        expected = str(arguments.get("text") or "")
        try:
            value = read_clipboard()
        except Exception:
            return "unknown"
        if isinstance(value, Mapping):
            value = value.get("output", value.get("text", ""))
        actual = str(value or "")
        if expected and actual == expected:
            return {"status": "done",
                    "output": {"clipboard": actual, "verified": True}}
        if not actual or actual == "（剪贴板为空）":
            return "not_done"
        return "unknown"
    return probe


def text_readback_probe(read_text: Callable[[], Any], *,
                        argument: str = "text") -> Probe:
    """Verify a typed/clipboard effect by reading the target text back."""
    def probe(node: Any, error: str, run: Any, context: Any):
        arguments = getattr(node, "arguments", {}) or {}
        expected = str(arguments.get(argument) or "")
        try:
            actual = read_text()
        except Exception:
            return "unknown"
        if isinstance(actual, Mapping):
            actual = actual.get("output", actual.get("text", ""))
        actual = str(actual or "")
        if expected and expected in actual:
            return {"status": "done", "output": {"text": actual,
                                                 "verified": True}}
        if not actual:
            return "not_done"
        return "unknown"
    return probe


def file_probe(path_getter: Callable[[Any], str]) -> Probe:
    """Verify a file-producing capability by checking the target exists."""
    from pathlib import Path

    def probe(node: Any, error: str, run: Any, context: Any):
        try:
            path = str(path_getter(node) or "")
        except Exception:
            return "unknown"
        if not path:
            return "unknown"
        target = Path(path).expanduser()
        return "done" if target.is_file() else "not_done"
    return probe
