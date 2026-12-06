"""Explicit composition for the terminal tool catalog and dispatch port."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ToolPortDependencies:
    catalog_specs: Callable[[Any, dict, str], list[dict]]
    catalog_services: Callable[[], Any]
    computer_config: Callable[[dict], dict]
    artifacts: Callable[[], Any]
    platform_execute: Callable[[str, dict, dict, str], dict]
    tool_services: Callable[[], Any]


def tool_specs(deps: ToolPortDependencies, config: dict,
               session_id: str = "") -> list[dict]:
    specs = deps.catalog_specs(
        deps.catalog_services(), config, session_id)
    if deps.computer_config(config).get("enabled") is False:
        return specs
    specs.extend([
        {"type": "function", "function": {
            "name": "read_artifact",
            "description": "Read a stored large tool result by artifact_id. "
                           "Use offset/limit to page through long text.",
            "parameters": {"type": "object", "properties": {
                "artifact_id": {"type": "string"},
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1,
                          "maximum": 500000}},
                "required": ["artifact_id"],
                "additionalProperties": False}}},
        {"type": "function", "function": {
            "name": "list_artifacts",
            "description": "List large tool results stored for this session.",
            "parameters": {"type": "object", "properties": {
                "limit": {"type": "integer", "minimum": 1,
                          "maximum": 100}},
                "additionalProperties": False}}},
    ])
    return specs


def execute_tool(deps: ToolPortDependencies, name: str, arguments: dict,
                 config: dict, session_id: str = "") -> dict:
    if name == "read_artifact":
        record = deps.artifacts().get(
            str(arguments.get("artifact_id") or ""),
            offset=int(arguments.get("offset") or 0),
            limit=int(arguments.get("limit") or 200_000))
        if record is None:
            return {"ok": False, "error": "没有这个 artifact"}
        return {"ok": True, "output": record}
    if name == "list_artifacts":
        return {"ok": True, "output": deps.artifacts().list(
            session_id=session_id,
            limit=int(arguments.get("limit") or 50))}
    return deps.platform_execute(
        deps.tool_services(), name, arguments, config, session_id)
