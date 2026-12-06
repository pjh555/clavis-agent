"""Opt-in device profiles for one deterministic, read-only Android route."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path


SETTINGS_PACKAGE = "com.android.settings"
_GOALS = frozenset({"查看电池用量", "查看电池使用情况", "打开电池用量",
                    "查看手机电池用量", "查看手机电池使用情况",
                    "open battery usage", "show battery usage", "view battery usage",
                    "show android battery usage", "view android battery usage"})
ENTRY_LABELS = frozenset({"battery", "电池", "電池"})
DESTINATION_LABELS = frozenset({"battery usage", "电池用量", "电池使用情况", "電池用量"})


@dataclass(frozen=True)
class BatteryRoute:
    before_activity: str
    after_activity: str


def matches_battery_goal(goal: str) -> bool:
    return " ".join(goal.strip().rstrip("。.!！").casefold().split()) in _GOALS


def load_battery_route(path: Path, *, device: str, version: str,
                       screen: list[int]) -> BatteryRoute | None:
    try:
        with path.open(encoding="utf-8") as source:
            value = json.loads(source.read(32_769))
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or value.get("schema") != 1:
        return None
    if (not version or value.get("device") != device or value.get("version") != version
            or value.get("screen") != screen or value.get("package") != SETTINGS_PACKAGE):
        return None
    before, after = value.get("before_activity"), value.get("after_activity")
    if not all(isinstance(item, str) and re.fullmatch(
            r"com\.android\.settings\.[\w.$]+", item) for item in (before, after)):
        return None
    return BatteryRoute(before, after)
