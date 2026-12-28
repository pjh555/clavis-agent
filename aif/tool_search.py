"""Deferred tool schemas with a small always-on core catalog.

Providers charge context for every tool schema on every model call.  The full
catalog is large enough that most turns only need a small core plus a discovery
step.  ``ToolSearchIndex`` keeps the full capability set executable while
exposing only core schemas to the model; ``tool_search`` adds matching schemas
to the next model request.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

# Tools that are useful on almost every desktop turn.  Everything else is
# discoverable.  Unknown/custom tools are always exposed so test doubles and
# host extensions do not silently disappear.
CORE_TOOLS = frozenset({
    "tool_search",
    "desktop_ui_tree", "desktop_ui_action", "open_app",
    "list_windows",
    "list_installed_apps",
    "focus_window",
    "open_url",
    "web_search",
    "read_url",
    "read_attachment",
    "read_artifact",
    "list_artifacts",
    "load_skill",
    "delegate_subagents",
    "run_shell",
    "type_text",
    "press_key",
    "key_combo",
    "get_clipboard",
    "set_clipboard",
    "set_audio_volume",
    "list_audio_devices",
    "list_monitors",
    "read_focused_app_text",
    "list_transfer_devices",
    "android_current_activity",
    "android_list_apps",
    "android_ui_dump",
    "app_task",
    "android_semantic",
    "capture_screen",
    "ocr_image",
    "analyze_image",
    "translate_text",
    "create_document",
})

# Known optional tools.  This is deliberately explicit: a newly added tool is
# exposed by default until it is classified here.
DEFERRED_TOOLS = frozenset({
    "android_list_apps", "android_ui_dump", "android_tap",
    "android_find_and_tap", "android_swipe", "android_keyevent",
    "android_input_text", "android_screenshot", "android_semantic",
    "app_task",
    "list_monitors", "focus_monitor", "move_window_to_monitor",
    "close_window", "toggle_fullscreen", "annotate_document",
    "desktop_move", "desktop_click",
    "list_audio_devices", "set_default_audio_device",
    "read_focused_app_text",
    "analyze_image", "translate_screen", "translate_text",
    "list_transfer_devices", "send_file_to_device",
    "pull_file_from_device", "receive_files_from_phone",
    "manage_mcp", "manage_skill",
    "office_get_status", "office_get_context", "office_insert_text",
    "office_insert_table", "office_format_selection",
    "office_insert_image", "office_edit_selected_image",
})

TOOL_SEARCH_SPEC = {
    "type": "function",
    "function": {
        "name": "tool_search",
        "description": (
            "Search the deferred tool catalog when the currently visible tools "
            "cannot complete the task. Use task keywords such as 'android', "
            "'office', 'monitor', 'audio', 'transfer', 'translate' or 'image'. "
            "Matched tool schemas become available on the next model step. "
            "Do not guess parameters; search first, then call the returned tool."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string",
                          "description": "Task keywords or tool name"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 12},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
}


def spec_name(spec: Any) -> str:
    if not isinstance(spec, Mapping):
        return ""
    function = spec.get("function") if isinstance(spec.get("function"), Mapping) else spec
    return str(function.get("name") or "")


def _terms(value: str) -> list[str]:
    return [item for item in re.split(r"[^a-z0-9\u4e00-\u9fff]+",
                                      value.casefold()) if item]


@dataclass
class ToolSearchIndex:
    specs: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.specs = [dict(item) for item in self.specs
                      if isinstance(item, Mapping) and spec_name(item)]

    def initial(self, *, enabled: bool = True,
                allowlist: Iterable[str] | None = None,
                denylist: Iterable[str] | None = None,
                preload: Iterable[str] | None = None) -> list[dict[str, Any]]:
        allowed = {str(item) for item in allowlist} if allowlist is not None else None
        denied = {str(item) for item in denylist or ()}
        preloaded = {str(item) for item in preload or ()}
        for spec in self.specs:
            function = spec.get("function") if isinstance(spec.get("function"),
                                                          Mapping) else spec
            if function.get("preload") is True:
                preloaded.add(spec_name(spec))
        if not enabled:
            return [spec for spec in self.specs
                    if spec_name(spec) not in denied
                    and (allowed is None or spec_name(spec) in allowed)]
        visible = []
        for spec in self.specs:
            name = spec_name(spec)
            if name in denied:
                continue
            if allowed is not None:
                if name in allowed:
                    visible.append(spec)
                continue
            # Core, preload-marked and unknown/custom tools stay visible;
            # known optional tools are discoverable through tool_search.
            if name in preloaded or name in CORE_TOOLS or name not in DEFERRED_TOOLS:
                visible.append(spec)
        if allowed is None or "tool_search" in allowed:
            visible.append(dict(TOOL_SEARCH_SPEC))
        return _dedupe(visible)

    def search(self, query: str, *, limit: int = 6) -> list[dict[str, Any]]:
        terms = _terms(str(query or ""))
        if not terms:
            return []
        scored: list[tuple[float, str, dict[str, Any]]] = []
        for spec in self.specs:
            name = spec_name(spec)
            if name == "tool_search":
                continue
            function = spec.get("function") if isinstance(spec.get("function"),
                                                          Mapping) else spec
            fields = {
                "name": name.casefold(),
                "description": str(function.get("description") or "").casefold(),
                "summary": str(function.get("summary") or "").casefold(),
                "search_hint": str(function.get("searchHint")
                                   or function.get("search_hint") or "").casefold(),
                "category": str(function.get("category") or "").casefold(),
                "rejects": str(function.get("rejects") or "").casefold(),
            }
            tags = [str(item).casefold()
                    for item in (function.get("tags") or [])]
            scope = [str(item).casefold()
                     for item in (function.get("scope") or [])]
            score = 0.0
            for term in terms:
                if fields["name"] == term:
                    score += 10.0
                elif term in fields["name"]:
                    score += 4.0
                score += 3.0 if term in fields["summary"] else 0.0
                score += 2.0 if term in fields["search_hint"] else 0.0
                score += 2.0 if term in fields["category"] else 0.0
                score += 1.0 if term in fields["description"] else 0.0
                score += 1.0 if any(term in item for item in tags) else 0.0
                score += 1.0 if any(term in item for item in scope) else 0.0
                score += 1.0 if term in fields["rejects"] else 0.0
            if score:
                scored.append((score, name, spec))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [dict(item[2]) for item in scored[:max(1, int(limit))]]


def _dedupe(specs: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    by_name: dict[str, dict[str, Any]] = {}
    for spec in specs:
        name = spec_name(spec)
        if name and name not in by_name:
            by_name[name] = dict(spec)
    return list(by_name.values())


def merge_tools(current: Iterable[Mapping[str, Any]],
                additions: Iterable[Mapping[str, Any]]
                ) -> list[dict[str, Any]]:
    merged = _dedupe(current)
    seen = {spec_name(item) for item in merged}
    for spec in additions:
        name = spec_name(spec)
        if name and name not in seen:
            merged.append(dict(spec))
            seen.add(name)
    return merged
