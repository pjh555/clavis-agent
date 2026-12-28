"""Resolve desktop identities without treating arbitrary title fragments as app IDs."""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping


def needs_tree(goal: str) -> bool:
    """Keep explicit UI-tree requests out of unrelated shortcut plans."""
    return bool(re.search(r"qt\s*quick|quickshell|at[- ]?spi|控件树|界面树|ui\s*(?:树|tree)",
                          goal or "", re.I))


def mentioned_app(goal: str, installed: Iterable[dict]) -> dict | None:
    text = goal.casefold()
    rank = 0
    result = None
    for app in installed:
        for key in ("id", "name"):
            token = str(app.get(key) or "").casefold()
            if token and token in text:
                if len(token) > rank:
                    rank, result = len(token), app
                elif len(token) == rank and app != result:
                    result = None
    return result


def matches(window: dict, app: dict) -> bool:
    desktop_id = str(app.get("id") or "").casefold().removesuffix(".desktop")
    name = str(app.get("name") or "").casefold()
    cls = str(app.get("startup_wm_class") or "").casefold()
    actual = str(window.get("app_id") or "").casefold().removesuffix(".desktop")
    if actual:
        return actual in {desktop_id, name, cls, desktop_id.rsplit(".", 1)[-1]}
    return bool(name and name == str(window.get("title") or "").casefold())


def select_window(windows: Iterable[dict], app: dict) -> dict | None:
    candidates = [win for win in windows if win.get("id") and matches(win, app)]
    return next((win for win in candidates if win.get("is_focused") or win.get("focused")),
                candidates[0] if candidates else None)


def task_backends(cc: Mapping) -> list[str]:
    """Auto routing is available only when either destination is permitted."""
    mobile = cc.get("allow_android", True)
    desktop = cc.get("allow_windows", True) and cc.get("allow_input", True)
    if mobile and desktop:
        return ["auto", "android", "desktop"]
    if desktop:
        return ["desktop"]
    return ["android"] if mobile else []
