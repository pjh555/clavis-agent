"""XDG application catalog shared by desktop tools and legacy agent callers."""
from __future__ import annotations

import os
import re
import shutil
import threading
import time
from pathlib import Path

APP_CACHE_LOCK = threading.RLock()
APP_CACHE = {"time": 0.0, "apps": [], "environment": None}
APP_CACHE_TTL = 15.0


def _desktop_dirs() -> list[Path]:
    data_home = Path(os.environ.get("XDG_DATA_HOME", ""))
    if not data_home.is_absolute():
        data_home = Path.home() / ".local/share"
    data_dirs = os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    roots = [
        data_home,
        *(Path(item) for item in data_dirs.split(os.pathsep) if os.path.isabs(item)),
        data_home / "flatpak/exports/share",
        Path("/var/lib/flatpak/exports/share"),
        Path("/var/lib/snapd/desktop"),
    ]
    return [root / "applications" for root in dict.fromkeys(roots)]


def _desktop_value(section: dict, key: str) -> str:
    for candidate in (f"{key}[zh_CN]", f"{key}[zh]", f"{key}[en_US]", key):
        value = section.get(candidate)
        if value:
            return value
    return ""


def _show_in_desktop(section: dict) -> bool:
    only = section.get("OnlyShowIn", "").split(";")
    excluded = section.get("NotShowIn", "").split(";")
    for desktop in os.environ.get("XDG_CURRENT_DESKTOP", "").split(":"):
        if desktop and desktop in only:
            return True
        if desktop and desktop in excluded:
            return False
    return "OnlyShowIn" not in section


def _parse_desktop_entry(path: Path) -> dict | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    section = {}
    in_desktop = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("["):
            in_desktop = line == "[Desktop Entry]"
            continue
        if not in_desktop or not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        section[key.strip()] = value.strip()
    if section.get("Type", "Application") != "Application":
        return None
    if section.get("Hidden", "false").lower() == "true":
        return None
    if section.get("NoDisplay", "false").lower() == "true":
        return None
    if not _show_in_desktop(section):
        return None
    try_exec = section.get("TryExec")
    if try_exec and ("\0" in try_exec or not shutil.which(try_exec)):
        return None
    name = _desktop_value(section, "Name").strip()
    exec_line = _desktop_value(section, "Exec").strip()
    if not name or not exec_line:
        return None
    # Strip desktop field codes such as %U, %F, %i, %c; keep the command
    # useful for the fallback spawn path.
    command = re.sub(r"%([%a-zA-Z])", lambda m: "%" if m[1] == "%" else "", exec_line).strip()
    if not command:
        return None
    return {
        "id": path.name,
        "name": name,
        "command": command,
        "icon": _desktop_value(section, "Icon"),
        "terminal": section.get("Terminal", "false").lower() == "true",
        "startup_wm_class": section.get("StartupWMClass", ""),
        "path": str(path),
    }


def installed_apps() -> list[dict]:
    with APP_CACHE_LOCK:
        now = time.monotonic()
        directories = _desktop_dirs()
        environment = (directories, os.getenv("XDG_CURRENT_DESKTOP"), os.getenv("PATH"))
        if (APP_CACHE.get("environment") == environment
                and now - APP_CACHE["time"] < APP_CACHE_TTL):
            return [dict(item) for item in APP_CACHE["apps"]]
        apps = []
        seen = set()
        for directory in directories:
            if not directory.is_dir():
                continue
            for path in sorted(directory.rglob("*.desktop")):
                desktop_id = "-".join(path.relative_to(directory).parts)
                if desktop_id in seen or not path.is_file():
                    continue
                # Reserve the ID before filtering. Hidden=true in the user
                # directory is a deletion of the corresponding system entry.
                seen.add(desktop_id)
                entry = _parse_desktop_entry(path)
                if entry:
                    entry["id"] = desktop_id
                    apps.append(entry)
        apps.sort(key=lambda item: (item["name"].casefold(), item["id"]))
        APP_CACHE.update(apps=apps, time=now, environment=environment)
        return [dict(item) for item in apps]


def search_installed_apps(query: str = "", limit: int = 60) -> list[dict]:
    needle = str(query or "").strip().casefold()
    apps = installed_apps()
    if needle:
        apps = [app for app in apps if needle in app["name"].casefold() or needle in app["id"].casefold()
                or needle in app["command"].casefold()]
    return apps[:max(1, min(120, int(limit or 60)))]


def find_installed_app(target: str) -> dict | None:
    target = str(target or "").strip()
    if not target:
        return None
    apps = installed_apps()
    for app in apps:
        if app["id"] == target:
            return app
    for app in apps:
        if app["name"] == target:
            return app
    matches = search_installed_apps(target, 1)
    return matches[0] if matches else None
