"""Bounded Linux AT-SPI trees and actions for a single, explicit application.

The public tree contains labels, never EditableText contents. Revisions also
cover the process, D-Bus object paths and action indices. No proxy survives a
request. The provider can still change between a D-Bus read and a write.
"""
from __future__ import annotations

import hashlib
import json
import math
import threading
from dataclasses import dataclass
from time import monotonic
from typing import Any

from ..action_context import action_cancelled
from ..surfaces import accessibility
from ..surfaces.clipboard import is_secret
from .protocol import MAX_NODES, VERSION, failure

_LOCK = threading.Lock()
_MAX_APPS = 128
_MAX_DEPTH = 32
_SCAN_SECONDS = 5.0
_CHECKABLE = {"check box", "check menu item", "toggle button", "switch"}
_NUMERIC = {"slider", "spin button", "scroll bar", "dial"}


@dataclass
class _Control:
    node: Any
    row: dict
    indices: dict[str, int]
    limits: tuple[float, float] | None

    def identity(self) -> tuple:
        return self.row, getattr(self.node, "path", ""), self.indices, self.limits


def _find_app(desktop: Any, target: str, deadline: float) -> tuple[Any, int] | dict:
    by_pid = target.startswith("pid:")
    key = target[4:] if by_pid else target.casefold()
    if by_pid and (not key.isascii() or not key.isdecimal() or int(key) < 1):
        return failure("invalid_request", "Expected a positive pid:<number>.")
    count = desktop.get_child_count()
    if not 0 <= count <= _MAX_APPS:
        return failure("unavailable", "Cannot enumerate the application list safely.")
    found = None
    for i in range(count):
        if monotonic() >= deadline:
            return failure("unavailable", "Application lookup timed out.")
        app = desktop.get_child_at_index(i)
        if hasattr(app, "clear_cache_single"):
            app.clear_cache_single()
        matches = (app.get_process_id() == int(key) if by_pid
                   else (app.get_name() or "").casefold() == key)
        if matches:
            if found is not None:
                return failure("ambiguous_target", "More than one application matches the target.")
            found = app
    if found is None:
        return failure("target_not_found", "No matching AT-SPI application.")
    pid = found.get_process_id()
    if pid <= 0 or (by_pid and pid != int(key)):
        return failure("unavailable", "Cannot establish the application identity.")
    # Older libatspi provides only the recursive cache invalidation API.
    if not hasattr(found, "clear_cache_single") and hasattr(found, "clear_cache"):
        found.clear_cache()
    return found, pid


def _action_indices(node: Any, role: str) -> dict[str, int]:
    # Unknown actions (including "delete") must never become a default click.
    indices = {}
    for i in range(min(node.get_n_actions(), 16)):
        name = (node.get_action_name(i) or "").casefold()
        if name in {"click", "press", "activate"}:
            indices.setdefault("click", i)
        elif name == "toggle":
            indices.setdefault("toggle", i)
    if role in _CHECKABLE and "click" in indices:
        indices.setdefault("toggle", indices["click"])
    return indices


def _read(api: Any, node: Any, role: str, node_id: str, parent: str) -> _Control | None:
    """Inspect a visible non-protected node without reading text buffers."""
    states = node.get_state_set()
    st = api.StateType
    if (states.contains(st.DEFUNCT) or not states.contains(st.SHOWING)
            or not states.contains(st.VISIBLE)):
        return None
    enabled = states.contains(st.ENABLED) and states.contains(st.SENSITIVE)
    name = node.get_name() or ""
    try:
        object_name = node.get_accessible_id() or ""
    except Exception:  # optional on older applications
        object_name = ""
    if is_secret(name) or is_secret(object_name):
        return None
    interfaces = set(node.get_interfaces())
    bounds = dict(x=0, y=0, width=0, height=0)
    if "Component" in interfaces:
        try:
            extent = node.get_extents(api.CoordType.SCREEN)
            bounds = {key: int(getattr(extent, key)) for key in bounds}
        except Exception:  # screen coordinates may be unavailable on Wayland
            pass
    indices = _action_indices(node, role) if enabled and "Action" in interfaces else {}
    actions = list(indices)
    row = dict(id=node_id, parent=parent, role=role, name=name[:512],
               object_name=object_name[:256], enabled=enabled, bounds=bounds,
               focused=states.contains(st.FOCUSED), actions=actions)
    if role in _CHECKABLE or role == "radio button":
        row["checked"] = states.contains(st.CHECKED)
    if enabled and "Component" in interfaces and states.contains(st.FOCUSABLE):
        actions.append("focus")
    can_write = enabled and not states.contains(st.READ_ONLY)
    if can_write and "EditableText" in interfaces and states.contains(st.EDITABLE):
        actions.append("set_text")
    limits = None
    if role in _NUMERIC and "Value" in interfaces:
        current = node.get_current_value()
        low, high = node.get_minimum_value(), node.get_maximum_value()
        if all(math.isfinite(v) for v in (current, low, high)) and low <= current <= high:
            row.update(value=current, minimum=low, maximum=high)
            if can_write and low < high:
                limits = (low, high)
                actions.append("set_value")
    row["writable"] = "set_text" in actions or "set_value" in actions
    return _Control(node, row, indices, limits)


def _scan(target: str, max_nodes: int, wanted: str = "") -> tuple[dict, _Control | None]:
    if (not isinstance(target, str) or not target.strip() or len(target) > 256
            or "\0" in target or type(max_nodes) is not int or not 1 <= max_nodes <= MAX_NODES):
        return failure("invalid_request", f"Expected an application name or PID and 1–{MAX_NODES} nodes."), None
    deadline = monotonic() + _SCAN_SECONDS
    try:
        api, desktop = accessibility._desktop()
        selected = _find_app(desktop, target, deadline)
    except Exception:
        return failure("unavailable", "AT-SPI application list unavailable."), None
    if isinstance(selected, dict):
        return selected, None
    app, pid = selected
    rows, identities = [], []
    expected = None
    truncated = False
    remaining = max(64, 4 * max_nodes)

    def walk(node: Any, path: str, parent: str, depth: int) -> None:
        nonlocal expected, truncated, remaining
        remaining -= 1
        try:
            if hasattr(node, "clear_cache_single"):
                node.clear_cache_single()
            role = node.get_role_name()
            if accessibility._protected(node, role):
                return
            control = _read(api, node, role, path, parent)
            if control:
                rows.append(control.row)
                identities.append(control.identity())
                if path == wanted:
                    expected = identities[-1]
                parent = path
            count = node.get_child_count()
            if count < 0 or (count and depth >= _MAX_DEPTH):
                truncated = True
                return
            for i in range(count):
                if remaining <= 0 or len(rows) >= max_nodes or monotonic() >= deadline:
                    truncated = True
                    return
                walk(node.get_child_at_index(i), f"{path}.{i}", parent, depth + 1)
        except Exception:
            # Applications can close windows mid-scan. Never echo provider
            # exceptions because they may include input or other private data.
            truncated = True

    walk(app, "0", "", 0)
    match = None
    if expected:
        # Resolve from the app again: a removed proxy can still answer reads.
        node = app
        try:
            if not hasattr(app, "clear_cache_single") and hasattr(app, "clear_cache"):
                app.clear_cache()
            for part in wanted.split(".")[1:]:
                if hasattr(node, "clear_cache_single"):
                    node.clear_cache_single()
                if accessibility._protected(node, node.get_role_name()):
                    return failure("stale_revision", "The requested branch became private."), None
                node = node.get_child_at_index(int(part))
            if hasattr(node, "clear_cache_single"):
                node.clear_cache_single()
            role = node.get_role_name()
            if not accessibility._protected(node, role):
                match = _read(api, node, role, wanted, expected[0]["parent"])
        except Exception:
            pass
        if not match or match.identity() != expected:
            return failure("stale_revision", "The requested node changed. Capture it again."), None
    identity = [target, pid, max_nodes, truncated, identities]
    revision = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return dict(ok=True, version=VERSION, target=target, revision=revision,
                nodes=rows, truncated=truncated), match


def _invoke(target: str, control: _Control, action: str, value: object) -> dict:
    node = control.node
    if action not in control.row["actions"]:
        return failure("unsupported_action", "The node does not offer this action.")
    if value is not None and action not in {"set_text", "set_value"}:
        return failure("invalid_request", "This action takes no value.")
    try:
        if action == "set_text":
            if not isinstance(value, str) or len(value) > 4096 or "\0" in value:
                return failure("invalid_request", "Expected text of up to 4096 characters.")
            done = node.set_text_contents(value)
        elif action == "set_value":
            if (type(value) not in (int, float) or not control.limits
                    or not control.limits[0] <= value <= control.limits[1]):
                return failure("invalid_request", "Expected a number within the control range.")
            done = node.set_current_value(float(value))
        elif action == "focus":
            done = node.grab_focus()
        else:
            done = node.do_action(control.indices[action])
    except Exception:
        done = False
    if not done:
        return failure("action_failed", "The AT-SPI provider did not confirm this action.")
    return dict(ok=True, version=VERSION, target=target, action=action, node_id=control.row["id"])


class AtspiBackend:
    """Capture an application or dispatch one revision-bound semantic action."""

    def capture(self, *, target: str, max_nodes: int = 300) -> dict:
        with _LOCK:
            return _scan(target, max_nodes)[0]

    def perform(self, *, target: str, max_nodes: int, revision: str,
                node_id: str, action: str, value: object = None) -> dict:
        if not all(isinstance(s, str) and s for s in (revision, node_id, action)):
            return failure("invalid_request", "Revision, node ID and action are required.")
        with _LOCK:
            tree, control = _scan(target, max_nodes, node_id)
            if not tree["ok"]:
                return tree
            if revision != tree["revision"]:
                return failure("stale_revision", "The application tree changed. Capture it again.")
            if not control:
                return failure("node_not_found", "No such node in the current tree.")
            # A stop may arrive during the preceding synchronous D-Bus scan.
            if action_cancelled():
                return failure("cancelled", "Action cancelled before dispatch.")
            return _invoke(target, control, action, value)
