"""Linux/Wayland deployment probe for /health (read-only, no side effects)."""
from __future__ import annotations

import os
import shutil
from typing import Any, Mapping


BINARIES = ("niri", "wtype", "wl-copy", "wl-paste", "pactl", "adb",
            "droidloomctl", "ydotool")


def probe_platform(*, env: Mapping[str, str] | None = None,
                   which=shutil.which) -> dict[str, Any]:
    environ = dict(env if env is not None else os.environ)
    binaries: dict[str, dict[str, Any]] = {}
    for name in BINARIES:
        path = which(name) or ""
        binaries[name] = {"ok": bool(path), "path": path}
    wayland = bool(environ.get("WAYLAND_DISPLAY"))
    core = ("niri", "wl-copy", "wl-paste")
    ok = wayland and all(binaries[name]["ok"] for name in core)
    return {"wayland": wayland,
            "compositor": environ.get("XDG_CURRENT_DESKTOP", ""),
            "binaries": binaries,
            "status": "ok" if ok else "degraded",
            "core": list(core)}
