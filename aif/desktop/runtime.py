"""Session-owned observations, one-shot actions, and independent readback."""
from __future__ import annotations

import math
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable, Mapping

from ..action_context import action_cancelled
from .protocol import ACTIONS, MAX_NODES, TreeBackend, failure, finite_number, validate_tree


@dataclass(frozen=True)
class _Snapshot:
    session: str
    backend: str
    target: str
    limit: int
    revision: str
    expires: float
    nodes: dict[str, dict]


def _cache_node(node: dict) -> dict:
    data = {key: node[key] for key in ("id", "role", "object_name", "enabled",
                                       "checked", "minimum", "maximum") if key in node}
    data["actions"] = tuple(node["actions"])
    if "scroll" in node["actions"]:
        data["value"] = node["value"]
    return data


def _check_action(node: dict, action: str, value: object) -> dict | None:
    if not node["enabled"] or action not in ACTIONS or action not in node["actions"]:
        return failure("unsupported_action", "The current node does not offer this action.")
    if action == "set_text":
        if not isinstance(value, str) or len(value) > 4096 or "\0" in value:
            return failure("invalid_request", "Expected up to 4096 characters.")
    elif action in ("scroll", "set_value"):
        if (not finite_number(value)
                or (action == "set_value" and not node.get("minimum", -math.inf)
                    <= value <= node.get("maximum", math.inf))):
            return failure("invalid_request", "Expected a finite number within range.")
    elif value is not None:
        return failure("invalid_request", "This action takes no value.")
    return None


def _verified(before: dict, after: dict | None, action: str, value: object) -> bool | None:
    """None means the requested effect is not observable, including ordinary clicks."""
    if not after or any(before.get(k) != after.get(k) for k in ("id", "role", "object_name")):
        return None
    if action == "focus":
        return after.get("focused")
    if action == "toggle" and "checked" in before and "checked" in after:
        return before["checked"] != after["checked"]
    if action == "set_text" and "value" in after:
        return after["value"] == value
    if action == "set_value" and isinstance(after.get("value"), (float, int)):
        return math.isclose(after["value"], value, abs_tol=1e-6)
    if action == "scroll" and "value" in before and "value" in after:
        return (after["value"] - before["value"]) * value > 0
    return None


class DesktopRuntime:
    """Keep node authority local. A model cannot redirect an action to a new target."""

    def __init__(self, backends: Mapping[str, TreeBackend], *,
                 clock: Callable[[], float] = time.monotonic,
                 ttl: float = 120, capacity: int = 32):
        self._backends = dict(backends)
        self._snapshots: OrderedDict[str, _Snapshot] = OrderedDict()
        self._clock, self._ttl, self._capacity = clock, ttl, max(1, capacity)
        self._lock = threading.RLock()

    @classmethod
    def linux(cls) -> DesktopRuntime:
        from ..platform.linux import graphical_env
        from .atspi import AtspiBackend
        from .qtquick import QtQuickBackend
        return cls({"qtquick": QtQuickBackend(environment=graphical_env),
                    "atspi": AtspiBackend()})

    def _prune(self) -> None:
        while self._snapshots and next(iter(self._snapshots.values())).expires <= self._clock():
            self._snapshots.popitem(last=False)

    def _capture(self, backend: str, target: str, limit: int) -> dict:
        try:
            reply = self._backends[backend].capture(target=target, max_nodes=limit)
            return validate_tree(reply, target, limit)
        except Exception:
            return failure("unavailable", "The desktop provider could not inspect this application.")

    def _valid_target(self, backend: str, target: str, limit: int) -> bool:
        return (isinstance(backend, str) and backend in self._backends
                and isinstance(target, str) and bool(target.strip()) and "\0" not in target
                and len(target) <= 256 and type(limit) is int and 1 <= limit <= MAX_NODES)

    def sample(self, *, backend: str, target: str, max_nodes: int = 300) -> dict:
        """Read a passive frame without minting, evicting or replacing an action snapshot."""
        if not self._valid_target(backend, target, max_nodes):
            return failure("invalid_request", "Provide a backend, explicit target and valid tree limit.")
        if backend == "atspi":  # AT-SPI has no outstanding capture state.
            return self._capture(backend, target, max_nodes)
        watch = getattr(self._backends[backend], "watch", None)
        if watch is None:
            return failure("unavailable", "Passive observation unavailable.")
        try:
            return validate_tree(watch(target=target, max_nodes=max_nodes), target, max_nodes)
        except Exception:
            return failure("unavailable", "The desktop provider could not inspect this application.")

    def observe(self, session: str, *, backend: str, target: str, max_nodes: int = 300,
                query: str = "", role: str = "") -> dict:
        if (not self._valid_target(backend, target, max_nodes)
                or not isinstance(query, str) or not isinstance(role, str)):
            return failure("invalid_request", "Provide a backend, explicit target and valid tree limit.")
        with self._lock:
            tree = self._capture(backend, target, max_nodes)
            if not tree["ok"]:
                return tree
            nodes = [n for n in tree["nodes"]
                     if (not role or role.casefold() == n["role"].casefold())
                     and (not query or any(query.casefold() in str(n.get(k, "")).casefold()
                                           for k in ("name", "object_name")))]
            token = secrets.token_urlsafe(18)
            # Retain only the information required for dispatch and verification.
            cached = {node["id"]: _cache_node(node) for node in nodes}
            self._prune()
            if len(self._snapshots) >= self._capacity:
                self._snapshots.popitem(last=False)
            self._snapshots[token] = _Snapshot(session, backend, target, max_nodes, tree["revision"],
                                                self._clock() + self._ttl, cached)
            output = {k: tree[k] for k in ("version", "revision", "truncated", "writable",
                                             "expires_in_ms") if k in tree}
            output.update(snapshot_id=token, backend=backend, target=target,
                          snapshot_ttl_seconds=self._ttl, nodes=nodes)
            return {"ok": True, "output": output}

    def approval_target(self, snapshot_id: str, node_id: str) -> dict | None:
        """Identify the actual application for the existing approval workflow."""
        with self._lock:
            self._prune()
            snap = self._snapshots.get(snapshot_id)
            if not snap or node_id not in snap.nodes:
                return None
            node = snap.nodes[node_id]
            return dict(backend=snap.backend, target=snap.target, revision=snap.revision,
                        node_id=node_id, role=node["role"], object_name=node.get("object_name", ""))

    def act(self, session: str, *, snapshot_id: str, node_id: str, action: str,
            value: object = None, dry_run: bool = False) -> dict:
        if (type(dry_run) is not bool or not all(isinstance(s, str) and s
                                                 for s in (snapshot_id, node_id, action))):
            return failure("invalid_request", "Expected snapshot_id, node_id and action.")
        with self._lock:
            self._prune()
            snap = self._snapshots.get(snapshot_id)
            if not snap or session != snap.session:
                return failure("stale_snapshot", "Capture a new tree in this session.")
            node = snap.nodes.get(node_id)
            if not node:
                return failure("node_not_found", "Choose a node returned by this snapshot.")
            invalid = _check_action(node, action, value)
            if invalid:
                return invalid
            result = dict(backend=snap.backend, target=snap.target, node_id=node_id,
                          action=action, dispatched=False, verified=None)
            if dry_run:
                return {"ok": True, "output": dict(result, dry_run=True)}
            # Consume before crossing the transport, including ambiguous timeouts.
            del self._snapshots[snapshot_id]
            if action_cancelled():
                return failure("cancelled", "Action cancelled before dispatch.")
            try:
                reply = self._backends[snap.backend].perform(
                    target=snap.target, max_nodes=snap.limit, revision=snap.revision,
                    node_id=node_id, action=action, value=value)
            except Exception:
                reply = failure("unknown_outcome", "Action status unknown. Inspect before continuing.")
            if not isinstance(reply, dict) or type(reply.get("ok")) is not bool:
                reply = failure("unknown_outcome", "No acknowledgement. Inspect before continuing.")
            if not reply["ok"]:
                # The operation journal must distinguish rejection before dispatch
                # from losing a reply after the application may have changed.
                if reply.get("code") in {"timeout", "invalid_response", "unknown_outcome",
                                         "action_failed", "transport_failed"}:
                    return {**reply, "uncertain": True}
                return reply
            result["dispatched"] = True
            # Only reads are retried. A successful dispatch does not prove the goal.
            for attempt in range(3):
                if attempt:
                    time.sleep(0.06 * attempt)
                if action_cancelled():
                    result["readback_error"] = "cancelled"
                    break
                after = self._capture(snap.backend, snap.target, snap.limit)
                if not after["ok"]:
                    result["readback_error"] = after.get("code", "unavailable")
                    break
                match = next((n for n in after["nodes"] if n["id"] == node_id), None)
                result["verified"] = _verified(node, match, action, value)
                if result["verified"] is not False:
                    break
            return {"ok": True, "output": result}
