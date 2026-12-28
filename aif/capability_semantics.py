"""Typed semantic descriptions for capabilities used by the planner.

Tool names alone are a weak planning interface.  This layer exposes
preconditions, effects, resources, risk, cost and reversibility so plans can be
ranked and validated against intent rather than merely against names.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from .capability import TOOL_RISK
from .protocol import RiskLevel
from .resources import capability_resources


@dataclass(frozen=True)
class CapabilitySemantics:
    name: str
    category: str = "general"
    side_effect: bool = False
    risk: str = "low"
    cost: float = 0.2
    reversible: bool = True
    parallel_safe: bool = False
    idempotent: bool = False
    platforms: tuple[str, ...] = ()
    resources: tuple[str, ...] = ()
    preconditions: tuple[str, ...] = ()
    effects: tuple[str, ...] = ()
    description: str = ""
    success_rate: float = 0.5
    observations: int = 0
    avg_latency_ms: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "category": self.category,
                "side_effect": self.side_effect, "risk": self.risk,
                "cost": self.cost, "reversible": self.reversible,
                "parallel_safe": self.parallel_safe,
                "idempotent": self.idempotent,
                "platforms": list(self.platforms),
                "resources": list(self.resources),
                "preconditions": list(self.preconditions),
                "effects": list(self.effects),
                "description": self.description,
                "success_rate": round(self.success_rate, 3),
                "observations": self.observations,
                "avg_latency_ms": self.avg_latency_ms}


_OVERRIDES: dict[str, dict[str, Any]] = {
    "app_task": dict(category="control", side_effect=True, cost=0.7,
                     reversible=False, parallel_safe=False,
                     preconditions=("app_available", "screen_observable"),
                     effects=("app_state_changed",),
                     description="执行一个应用的 GUI 目标"),
    "android_semantic": dict(category="control", side_effect=True, cost=0.6,
                             reversible=False,
                             preconditions=("android_foreground",),
                             effects=("ui_state_changed",)),
    "android_tap": dict(category="control", side_effect=True, cost=0.3,
                        reversible=True, preconditions=("android_foreground",),
                        effects=("ui_state_changed",)),
    "android_swipe": dict(category="control", side_effect=True, cost=0.25,
                          reversible=True, effects=("scroll_changed",)),
    "desktop_ui_tree": dict(category="observation", cost=0.1, platforms=("desktop",),
                            effects=("ui_tree",)),
    "desktop_ui_action": dict(category="control", side_effect=True, cost=0.2,
                              reversible=False, platforms=("desktop",),
                              preconditions=("ui_tree",), effects=("ui_action_dispatched",)),
    "open_app": dict(category="navigation", side_effect=True, cost=0.2,
                     platforms=("desktop",), effects=("application_launched",)),
    "open_url": dict(category="navigation", side_effect=True, cost=0.2,
                     reversible=True, platforms=("desktop", "android"),
                     effects=("browser_opened",)),
    "focus_window": dict(category="navigation", side_effect=True, cost=0.1,
                         reversible=True, parallel_safe=True,
                         effects=("window_focused",)),
    "list_windows": dict(category="observation", cost=0.05,
                         parallel_safe=True, effects=("window_list",)),
    "web_search": dict(category="research", cost=0.4, parallel_safe=True,
                       effects=("search_results",)),
    "read_url": dict(category="research", cost=0.35, parallel_safe=True,
                     effects=("page_text",)),
    "read_attachment": dict(category="research", cost=0.2,
                            parallel_safe=True, effects=("attachment_text",)),
    "send_file_to_device": dict(category="transfer", side_effect=True,
                                cost=0.6, reversible=False,
                                effects=("file_transferred",)),
    "run_shell": dict(category="system", side_effect=True, risk="high",
                      cost=0.8, reversible=False, effects=("system_changed",)),
    "set_clipboard": dict(category="input", side_effect=True, cost=0.1,
                          reversible=True, effects=("clipboard_changed",)),
    "type_text": dict(category="input", side_effect=True, cost=0.2,
                      reversible=True, effects=("text_inserted",)),
    "press_key": dict(category="input", side_effect=True, cost=0.1,
                      reversible=True, effects=("key_sent",)),
    "create_document": dict(category="document", side_effect=True, cost=0.4,
                            reversible=True, effects=("document_created",)),
    "office_insert_text": dict(category="document", side_effect=True, cost=0.3,
                               reversible=True, effects=("document_edited",)),
}


class CapabilityRegistrySemantics:
    def __init__(self, entries: Iterable[CapabilitySemantics] = (),
                 *, learner: Any = None):
        self._entries = {entry.name: entry for entry in entries}
        self.learner = learner

    @classmethod
    def from_names(cls, names: Iterable[str], *,
                   learner: Any = None) -> "CapabilityRegistrySemantics":
        return cls((_describe(name) for name in names), learner=learner)

    @classmethod
    def from_registry(cls, registry: Any, *,
                      learner: Any = None) -> "CapabilityRegistrySemantics":
        try:
            return cls.from_names(registry.names(), learner=learner)
        except Exception:
            return cls(learner=learner)

    def get(self, name: str) -> CapabilitySemantics | None:
        return self._entries.get(str(name or ""))

    def describe(self, name: str) -> CapabilitySemantics:
        entry = self.get(name) or _describe(str(name or ""))
        if self.learner is not None:
            try:
                entry = self.learner.apply(entry)
            except Exception:
                pass
        return entry

    def all(self) -> list[CapabilitySemantics]:
        return sorted(self._entries.values(), key=lambda item: item.name)

    def block(self, names: Iterable[str] | None = None) -> str:
        wanted = [str(item) for item in names or () if str(item).strip()]
        if wanted:
            entries = [self.get(name) or _describe(name) for name in wanted]
        else:
            entries = self.all()
        if self.learner is not None:
            try:
                entries = [self.learner.apply(entry) for entry in entries]
            except Exception:
                pass
        return json.dumps([entry.as_dict() for entry in entries],
                          ensure_ascii=False, indent=2)

    def as_dict(self) -> dict[str, Any]:
        entries = self.all()
        if not entries:
            entries = [_describe(name) for name in _OVERRIDES]
        return {entry.name: entry.as_dict() for entry in entries}


def _describe(name: str) -> CapabilitySemantics:
    name = str(name or "")
    override = _OVERRIDES.get(name, {})
    risk = override.get("risk")
    if risk is None:
        value = TOOL_RISK.get(name, RiskLevel.LOW)
        risk = value.value if hasattr(value, "value") else str(value)
    category = override.get("category") or _category(name)
    side_effect = override.get("side_effect")
    if side_effect is None:
        side_effect = category not in ("observation", "research")
    return CapabilitySemantics(
        name=name, category=category, side_effect=bool(side_effect),
        risk=str(risk), cost=float(override.get("cost", 0.2)),
        reversible=bool(override.get("reversible", True)),
        parallel_safe=bool(override.get("parallel_safe", False)),
        idempotent=bool(override.get("idempotent", False)),
        platforms=tuple(override.get("platforms", ())),
        resources=tuple(capability_resources(name)),
        preconditions=tuple(override.get("preconditions", ())),
        effects=tuple(override.get("effects", ())),
        description=str(override.get("description") or ""),
    )


def _category(name: str) -> str:
    if name.startswith(("android_", "mcp__mobile__")) or name == "app_task":
        return "control"
    if name.startswith("office_") or "document" in name:
        return "document"
    if name in ("web_search", "read_url", "read_attachment"):
        return "research"
    if name in ("focus_window", "open_url", "close_window", "list_windows"):
        return "navigation"
    if name in ("get_clipboard", "set_clipboard", "type_text", "press_key"):
        return "input"
    if name in ("send_file_to_device", "pull_file_from_device",
                "receive_files_from_phone"):
        return "transfer"
    if name in ("run_shell", "manage_mcp", "manage_skill"):
        return "system"
    return "observation"
