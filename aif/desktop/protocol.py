"""Version 1 of the desktop tree protocol shared by the native adapters."""
from __future__ import annotations

import math
from typing import Protocol

VERSION = 1
ACTIONS = ("click", "focus", "toggle", "set_value", "set_text", "scroll")
MAX_NODES = 1000


class TreeBackend(Protocol):
    def capture(self, *, target: str, max_nodes: int) -> dict: ...

    def perform(self, *, target: str, max_nodes: int, revision: str,
                node_id: str, action: str, value: object = None) -> dict: ...


def failure(code: str, message: str) -> dict:
    return {"ok": False, "code": code, "error": message}


def finite_number(value: object) -> bool:
    # Reject booleans and integers too large for the Qt/JS numeric representation.
    return type(value) in (int, float) and abs(value) <= 1e100 and math.isfinite(value)


def _valid_state(node: dict) -> bool:
    if any(type(node[key]) is not bool for key in ("focused", "checked") if key in node):
        return False
    if any(not finite_number(node[key]) for key in ("minimum", "maximum") if key in node):
        return False
    if "scroll" in node["actions"] or "set_value" in node["actions"]:
        return finite_number(node.get("value"))
    return True


def validate_tree(tree: dict, target: str, limit: int) -> dict:
    """Reject mismatched or ambiguous trees before issuing a snapshot ID."""
    if not isinstance(tree, dict) or type(tree.get("ok")) is not bool:
        return failure("invalid_response", "Invalid desktop response")
    if not tree["ok"]:
        return tree
    nodes = tree.get("nodes")
    if (type(tree.get("version")) is not int or tree["version"] != VERSION or tree.get("target") != target
            or not isinstance(tree.get("revision"), str) or not tree["revision"]
            or not isinstance(nodes, list) or len(nodes) > limit):
        return failure("invalid_response", "Invalid tree header or node count")
    seen = set()
    for node in nodes:
        if (not isinstance(node, dict) or not isinstance(node.get("id"), str)
                or not node["id"] or node["id"] in seen
                or not isinstance(node.get("actions"), list)
                or not all(a in ACTIONS for a in node["actions"])
                or not isinstance(node.get("role"), str)
                or type(node.get("enabled")) is not bool or not _valid_state(node)):
            return failure("invalid_response", "Invalid or duplicate desktop node")
        seen.add(node["id"])
    return tree
