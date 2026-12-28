"""AT-SPI accessibility observation (OSWorld/SeeAct-style A11Y linearization).

A11Y text is cheaper and more precise than OCR for understanding what is
currently on screen, and it works without taking a screenshot.  It is optional:
when AT-SPI is unavailable the caller falls back to screenshot OCR.
"""
from __future__ import annotations

from typing import Any

from .clipboard import is_secret

_USEFUL_ROLES = {
    "frame", "window", "dialog", "panel", "push button", "toggle button",
    "check box", "radio button", "text", "entry",
    "label", "menu item", "combo box", "list item", "table cell",
    "page tab", "tool bar", "scroll bar", "status bar", "alert",
}


def available() -> bool:
    try:
        return _desktop()[1] is not None
    except Exception:
        return False


def _desktop():
    import gi  # type: ignore
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi  # type: ignore
    return Atspi, Atspi.get_desktop(0)


def _protected(node: Any, role: str) -> bool:
    """Check privacy markers before asking for labels or walking descendants."""
    if not role or any(word in role.casefold() for word in ("password", "protected", "secret")):
        return True
    if role in {"entry", "text", "editable text", "combo box"} and hasattr(node, "get_attributes"):
        attrs = node.get_attributes() or {}
        for key in ("text-input-type", "input-type", "type", "autocomplete"):
            if str(attrs.get(key, "")).casefold() in {
                "password", "current-password", "new-password", "one-time-code", "cc-csc",
            }:
                return True
    return False


def observe(*, limit: int = 6000, max_nodes: int = 400,
            role_filter: str = "") -> dict:
    """Linearize showing AT-SPI nodes with explicit evidence completeness.

    Every node carries a tri-state observation: ``known`` (the provider
    answered, even if the value is empty), ``absent`` (answered with nothing)
    or ``unknown`` (the read failed).  ``complete=False`` plus ``truncated``
    tells the caller this is a partial observation rather than a full window.
    ``role_filter`` is a cheap drill-down into one role's subtree.
    """
    try:
        atspi, desktop = _desktop()
        if desktop is None:
            raise RuntimeError("AT-SPI desktop unavailable")
        apps = int(desktop.get_child_count())
        if apps < 0:
            raise RuntimeError("AT-SPI desktop child count unavailable")
    except Exception as error:
        return {"ok": False, "error": str(error), "text": "", "complete": False,
                "nodes": [], "node_count": 0, "state": "unknown", "source": "atspi",
                "partial": True, "truncated": 0, "unknown": 1,
                "role_filter": role_filter}

    lines: list[str] = []
    nodes: list[dict] = []
    truncated = max(0, apps - 12)
    unknown = 0
    wanted = role_filter.casefold().strip()
    limit = max(0, int(limit))
    max_nodes = max(0, min(4000, int(max_nodes)))
    remaining = max(64, max_nodes * 4)
    chars = 0

    def full() -> bool:
        return remaining <= 0 or len(nodes) >= max_nodes or chars >= limit

    def walk_children(parent: Any, depth: int, count: int, width: int) -> None:
        nonlocal truncated, unknown, remaining
        truncated += max(0, count - width)
        for index in range(min(count, width)):
            if full():
                truncated += min(count, width) - index
                return
            remaining -= 1
            try:
                child = parent.get_child_at_index(index)
            except Exception:
                child = None
            if child is None:
                unknown += 1
            else:
                walk(child, depth)

    def walk(node: Any, depth: int = 0) -> None:
        nonlocal truncated, unknown, chars
        try:
            role = str(node.get_role_name() or "")
            if _protected(node, role):
                return
            name = str(node.get_name() or "").strip()
            description = str(node.get_description() or "").strip()
            if is_secret(name) or is_secret(description):
                return
        except Exception:
            unknown += 1
            return
        try:
            states = node.get_state_set()
            if states is None:
                raise RuntimeError("unknown AT-SPI visibility")
            visible = (states.contains(atspi.StateType.SHOWING)
                       and states.contains(atspi.StateType.VISIBLE))
        except Exception:
            visible = False
            unknown += 1
        if role in _USEFUL_ROLES and visible and (name or description):
            detail = name or description
            if description and description != name:
                detail += f" ({description})"
            bounds = None
            try:
                extents = node.get_extents(atspi.CoordType.SCREEN)
                if extents is not None and extents.width > 0 and extents.height > 0:
                    bounds = {"x": int(extents.x), "y": int(extents.y),
                              "width": int(extents.width),
                              "height": int(extents.height)}
            except Exception:
                bounds = None
            nodes.append({"role": role, "name": name, "description": description,
                          "state": "known", "depth": depth, "bounds": bounds})
            if not wanted or wanted in role.casefold():
                line = f"{'  ' * min(depth, 5)}{role}: {detail[:160]}"
                chars += len(line) + bool(lines)
                if chars > limit:
                    truncated += 1
                lines.append(line)
        try:
            children = int(node.get_child_count())
        except Exception:
            unknown += 1
            return
        if children < 0:
            unknown += 1
        else:
            walk_children(node, depth + 1, children, 80 if depth < 31 else 0)

    walk_children(desktop, 0, min(apps, 12), 12)

    text = "\n".join(lines)[:limit]
    return {"ok": True, "text": text, "nodes": nodes, "node_count": len(nodes),
            "complete": truncated == 0 and unknown == 0, "partial": truncated > 0 or unknown > 0,
            "truncated": truncated, "unknown": unknown,
            "state": "known" if nodes else ("unknown" if unknown or truncated else "absent"),
            "source": "atspi", "role_filter": role_filter}
