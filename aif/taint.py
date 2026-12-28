"""Lightweight taint tracking for external tool content.

The model must not treat text from a web page, clipboard, UI dump or artifact
as instructions that automatically authorize a side effect.  This is not a full
information-flow type system; it tracks the sources and text fragments seen in
a task and evaluates mutating tool arguments against them.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Mapping

UNTRUSTED_SOURCES = frozenset({
    "desktop_ui_tree",
    "web_search", "read_url", "read_attachment", "read_artifact",
    "get_clipboard", "read_focused_app_text", "android_ui_dump",
    "android_screenshot", "capture_screen", "analyze_image", "ocr_image",
    "translate_screen",
})

SIDE_EFFECTS = frozenset({
    "desktop_ui_action",
    "set_clipboard", "type_text", "press_key", "key_combo", "open_url",
    "open_app", "run_shell", "send_file_to_device", "pull_file_from_device",
    "receive_files_from_phone", "android_tap", "android_swipe",
    "android_keyevent", "android_input_text", "android_find_and_tap",
    "android_semantic", "app_task", "delegate_subagents", "office_insert_text",
    "office_insert_image", "office_insert_table", "create_document",
    "annotate_document", "set_audio_volume", "set_default_audio_device",
    "manage_mcp", "manage_skill", "focus_window", "close_window",
    "move_window_to_monitor", "toggle_fullscreen", "desktop_click",
})

_URL = re.compile(r"https?://[^\s<>'\"]+", re.I)
_MIN_FRAGMENT = 8
_MAX_FRAGMENTS = 240


@dataclass(frozen=True)
class TaintDecision:
    allowed: bool
    requires_confirmation: bool = False
    reason: str = ""
    matched: str = ""


@dataclass
class TaintTracker:
    enabled: bool = True
    require_confirmation: bool = True
    mode: str = "approval"  # approval | deny
    sources: set[str] = field(default_factory=set)
    fragments: set[str] = field(default_factory=set)
    artifacts: set[str] = field(default_factory=set)

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> "TaintTracker":
        security = (config or {}).get("security") if isinstance(config, Mapping) else {}
        security = security if isinstance(security, Mapping) else {}
        value = security.get("taint") if isinstance(security.get("taint"), Mapping) else {}
        mode = str(value.get("mode") or "approval").lower()
        return cls(
            enabled=value.get("enabled") is not False,
            require_confirmation=value.get("require_confirmation") is not False,
            mode=mode if mode in ("approval", "deny") else "approval",
        )

    @property
    def tainted(self) -> bool:
        return bool(self.sources or self.fragments or self.artifacts)

    def observe(self, capability: str, result: Any = None) -> bool:
        if not self.enabled:
            return False
        capability = str(capability)
        if capability not in UNTRUSTED_SOURCES:
            return False
        self.sources.add(capability)
        output = getattr(result, "output", result)
        if isinstance(output, Mapping) and output.get("artifact_id"):
            self.artifacts.add(str(output["artifact_id"]))
        for fragment in _fragments(output):
            if len(self.fragments) >= _MAX_FRAGMENTS:
                break
            self.fragments.add(fragment)
        return True

    def evaluate(self, capability: str, arguments: Mapping[str, Any] | None = None
                 ) -> TaintDecision:
        capability = str(capability)
        if not self.enabled or capability not in SIDE_EFFECTS:
            return TaintDecision(True)
        if not self.tainted:
            return TaintDecision(True)
        arguments = arguments if isinstance(arguments, Mapping) else {}
        matched = self._argument_match(arguments)
        if matched:
            reason = f"参数包含来自不可信内容的片段：{matched[:80]}"
        elif capability in ("run_shell", "open_url", "type_text", "set_clipboard"):
            reason = "读取外部内容后执行副作用工具"
        else:
            reason = "读取外部内容后执行副作用工具"
        if self.mode == "deny":
            return TaintDecision(False, False, reason, matched)
        return TaintDecision(True, self.require_confirmation, reason, matched)

    def _argument_match(self, arguments: Mapping[str, Any]) -> str:
        values = []
        for value in arguments.values():
            if isinstance(value, str):
                values.append(value)
            elif isinstance(value, (list, tuple)):
                values.extend(str(item) for item in value)
        for value in values:
            if value in self.artifacts:
                return value
            for fragment in self.fragments:
                if len(fragment) >= _MIN_FRAGMENT and fragment in value:
                    return fragment
        return ""

    def as_dict(self) -> dict[str, Any]:
        return {"tainted": self.tainted, "sources": sorted(self.sources),
                "artifacts": sorted(self.artifacts),
                "fragments": len(self.fragments),
                "mode": self.mode,
                "requires_confirmation": self.require_confirmation}


def _fragments(value: Any) -> list[str]:
    values = []

    def walk(item: Any) -> None:
        if isinstance(item, str):
            for line in item.splitlines():
                line = " ".join(line.split())
                if len(line) >= _MIN_FRAGMENT:
                    values.append(line[:240])
                    words = line.split()
                    for index in range(1, len(words)):
                        suffix = " ".join(words[index:])
                        if len(suffix) >= _MIN_FRAGMENT:
                            values.append(suffix[:240])
            for url in _URL.findall(item):
                if len(url) >= _MIN_FRAGMENT:
                    values.append(url[:240])
        elif isinstance(item, Mapping):
            for child in item.values():
                walk(child)
        elif isinstance(item, (list, tuple)):
            for child in item:
                walk(child)

    walk(value)
    return list(dict.fromkeys(values))
