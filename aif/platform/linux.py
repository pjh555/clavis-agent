"""Linux / Wayland platform adapter.

The adapter is intentionally command-driven: niri, wtype, wl-clipboard and
pactl are already the contract used by the rest of Clavis.  Swapping Hyprland
or GNOME later means replacing this file, not the runtimes above it.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Sequence

from .base import AudioSink, PlatformAdapter, WindowInfo


class LinuxWaylandPlatform(PlatformAdapter):
    def __init__(self, *, niri: str = "niri", wtype: str = "wtype",
                 wl_copy: str = "wl-copy", wl_paste: str = "wl-paste",
                 pactl: str = "pactl", gtk_launch: str = "gtk-launch"):
        self.niri = niri
        self.wtype = wtype
        self.wl_copy = wl_copy
        self.wl_paste = wl_paste
        self.pactl = pactl
        self.gtk_launch = gtk_launch

    def id(self) -> str:
        return "linux.wayland"

    @staticmethod
    def _which(binary: str) -> str:
        return shutil.which(binary) or binary

    def _run(self, args: Sequence[str], timeout: int = 15) -> subprocess.CompletedProcess:
        binary = self._which(str(args[0]))
        return subprocess.run([binary, *[str(a) for a in args[1:]]],
                              capture_output=True, text=True, timeout=timeout)

    def environment(self) -> dict:
        desktop = os.environ.get("XDG_CURRENT_DESKTOP") or os.environ.get("XDG_SESSION_DESKTOP") or ""
        session = os.environ.get("XDG_SESSION_TYPE") or ("wayland" if os.environ.get("WAYLAND_DISPLAY") else "")
        return {
            "desktop": desktop,
            "session": session,
            "wayland_display": os.environ.get("WAYLAND_DISPLAY", ""),
            "compositor": "niri" if self._which("niri") else "",
            "locale": os.environ.get("LANG", ""),
        }

    def list_windows(self) -> list[WindowInfo]:
        try:
            result = self._run(["niri", "msg", "--json", "windows"])
            if result.returncode != 0:
                return []
            data = json.loads(result.stdout or "[]")
        except (OSError, ValueError, subprocess.SubprocessError):
            return []
        windows = []
        for item in data if isinstance(data, list) else []:
            if not isinstance(item, dict):
                continue
            windows.append(WindowInfo(
                id=str(item.get("id") or ""),
                title=str(item.get("title") or ""),
                app_id=str(item.get("app_id") or ""),
                focused=bool(item.get("is_focused") or item.get("focused")),
                workspace=str(item.get("workspace_id") or ""),
            ))
        return windows

    def _window_action(self, action: str, window_id: str) -> bool:
        try:
            result = self._run(["niri", "msg", "action", action, "--id", str(window_id)])
            return result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def focus_window(self, window_id: str) -> bool:
        return self._window_action("focus-window", window_id)

    def close_window(self, window_id: str) -> bool:
        return self._window_action("close-window", window_id)

    def open_app(self, name: str = "", desktop_id: str = "", command: str = "") -> dict:
        try:
            if desktop_id:
                result = self._run([self.gtk_launch, desktop_id])
            elif command:
                result = self._run(["niri", "msg", "action", "spawn", "--", command])
            elif name:
                result = self._run([self.gtk_launch, name])
            else:
                return {"ok": False, "error": "缺少应用名称"}
            return {"ok": result.returncode == 0, "stderr": (result.stderr or "")[:400]}
        except (OSError, subprocess.SubprocessError) as error:
            return {"ok": False, "error": str(error)}

    def open_url(self, url: str) -> dict:
        try:
            result = self._run(["xdg-open", url])
            return {"ok": result.returncode == 0, "stderr": (result.stderr or "")[:400]}
        except (OSError, subprocess.SubprocessError) as error:
            return {"ok": False, "error": str(error)}

    def type_text(self, text: str) -> dict:
        try:
            result = self._run([self.wtype, "--", text])
            return {"ok": result.returncode == 0, "stderr": (result.stderr or "")[:400]}
        except (OSError, subprocess.SubprocessError) as error:
            return {"ok": False, "error": str(error)}

    def press_key(self, key: str) -> dict:
        try:
            result = self._run([self.wtype, "-k", key])
            return {"ok": result.returncode == 0, "stderr": (result.stderr or "")[:400]}
        except (OSError, subprocess.SubprocessError) as error:
            return {"ok": False, "error": str(error)}

    def clipboard_get(self) -> str:
        try:
            result = self._run([self.wl_paste, "--no-newline"])
            return result.stdout if result.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""

    def clipboard_set(self, text: str) -> dict:
        try:
            binary = self._which(self.wl_copy)
            result = subprocess.run([binary], input=text, text=True, capture_output=True,
                                    timeout=10)
            return {"ok": result.returncode == 0, "stderr": (result.stderr or "")[:400]}
        except (OSError, subprocess.SubprocessError) as error:
            return {"ok": False, "error": str(error)}

    def list_audio(self) -> list[AudioSink]:
        try:
            result = self._run(["pactl", "list", "short", "sinks"])
        except (OSError, subprocess.SubprocessError):
            return []
        sinks = []
        default = ""
        try:
            default_result = self._run(["pactl", "get-default-sink"])
            default = (default_result.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            pass
        for line in (result.stdout or "").splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                sinks.append(AudioSink(name=parts[1], description=parts[1],
                                       default=parts[1] == default))
        return sinks

    def set_volume(self, percent: int) -> dict:
        try:
            result = self._run(["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{int(percent)}%"])
            return {"ok": result.returncode == 0, "stderr": (result.stderr or "")[:400]}
        except (OSError, subprocess.SubprocessError) as error:
            return {"ok": False, "error": str(error)}
