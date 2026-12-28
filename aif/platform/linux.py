"""Linux/Wayland command adapter. Never interpolate UI text into a shell."""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Sequence

from .base import AudioSink, PlatformAdapter, WindowInfo


def graphical_env() -> dict:
    """Recover the Wayland/Niri session environment for systemd user services."""
    env = os.environ.copy()
    runtime = Path(env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    if runtime.is_dir():
        env["XDG_RUNTIME_DIR"] = str(runtime)
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime}/bus")
    if not env.get("WAYLAND_DISPLAY"):
        try:
            sockets = sorted(item.name for item in runtime.glob("wayland-*")
                             if not item.name.endswith(".lock"))
        except OSError:
            sockets = []
        if sockets:
            env["WAYLAND_DISPLAY"] = sockets[0]
    if not env.get("NIRI_SOCKET"):
        try:
            sockets = sorted(runtime.glob("niri.*.sock"),
                             key=lambda item: item.stat().st_mtime, reverse=True)
        except OSError:
            sockets = []
        if sockets:
            env["NIRI_SOCKET"] = str(sockets[0])
    if not env.get("AT_SPI_BUS"):
        bus = runtime / "at-spi" / "bus_0"
        if bus.exists():
            env["AT_SPI_BUS"] = f"unix:path={bus}"
    return env


def parse_windows(raw: str) -> list[WindowInfo]:
    windows = json.loads(raw)
    if not isinstance(windows, list):
        raise ValueError("niri windows 应返回数组")
    result = []
    for item in windows:
        if not isinstance(item, dict) or item.get("id") is None:
            raise ValueError("niri 窗口缺少 id")
        workspace = item.get("workspace_id")
        result.append(WindowInfo(
            id=str(item["id"]),
            pid=item["pid"] if type(item.get("pid")) is int and item["pid"] > 0 else None,
            title=str(item.get("title") or ""),
            app_id=str(item.get("app_id") or ""),
            focused=bool(item.get("is_focused", item.get("focused", False))),
            workspace="" if workspace is None else str(workspace),
        ))
    return result


def volume_command(percent: int, binary: str = "pactl") -> list[str]:
    percent = max(0, min(150, int(percent)))
    return [binary, "set-sink-volume", "@DEFAULT_SINK@", f"{percent}%"]


class LinuxWaylandPlatform(PlatformAdapter):
    def __init__(self, *, niri: str = "niri", wtype: str = "wtype",
                 wl_copy: str = "wl-copy", wl_paste: str = "wl-paste",
                 pactl: str = "pactl", gtk_launch: str = "gtk-launch",
                 xdg_open: str = "xdg-open"):
        self.niri = niri
        self.wtype = wtype
        self.wl_copy = wl_copy
        self.wl_paste = wl_paste
        self.pactl = pactl
        self.gtk_launch = gtk_launch
        self.xdg_open = xdg_open

    def id(self) -> str:
        return "linux.wayland"

    def environment(self) -> dict:
        env = graphical_env()
        desktop = env.get("XDG_CURRENT_DESKTOP") or env.get("XDG_SESSION_DESKTOP", "")
        display = env.get("WAYLAND_DISPLAY", "")
        return {
            "desktop": desktop,
            "session": env.get("XDG_SESSION_TYPE") or ("wayland" if display else ""),
            "wayland_display": display,
            "compositor": "niri" if env.get("NIRI_SOCKET") or "niri" in desktop.lower().split(":") else "",
            "locale": env.get("LANG", ""),
        }

    def _run(self, args: Sequence[str], timeout: int = 15, *,
             input_text: str | None = None, detach: bool = False) -> subprocess.CompletedProcess:
        # wl-copy forks a selection owner that keeps inherited pipes open.
        output = subprocess.DEVNULL if detach else subprocess.PIPE
        # Text mode normalizes CRLF to LF. Keep clipboard bytes intact until
        # decoding so a temporary selection can restore the exact line endings.
        raw = args[0] == self.wl_paste and input_text is None
        result = subprocess.run(list(args), input=input_text, text=not raw, timeout=timeout,
                                stdout=output, stderr=output, env=graphical_env())
        if raw:
            result.stdout = (result.stdout or b"").decode("utf-8")
            result.stderr = (result.stderr or b"").decode("utf-8", "replace")
        return result

    def _command(self, args: Sequence[str], **options) -> dict:
        try:
            result = self._run(args, **options)
        except FileNotFoundError:
            return {"ok": False, "error": f"找不到命令：{args[0]}"}
        except subprocess.TimeoutExpired:
            # str(TimeoutExpired) includes the command arguments.
            return {"ok": False, "error": f"{args[0]} 执行超时"}
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            return {"ok": False, "error": f"{args[0]}：{exc}"}
        stderr = (result.stderr or "").strip()[:400]
        if result.returncode:
            detail = stderr or f"退出码 {result.returncode}"
            return {"ok": False, "error": f"{args[0]}：{detail}", "stderr": stderr}
        return {"ok": True, "output": result.stdout or "", "stderr": stderr}

    def _read(self, args: Sequence[str]) -> str:
        """Keep legitimate empty results distinct from failed commands."""
        result = self._command(args)
        if not result["ok"]:
            raise RuntimeError(result["error"])
        return result["output"]

    def list_windows(self) -> list[WindowInfo]:
        return parse_windows(self._read([self.niri, "msg", "--json", "windows"]))

    def _window_action(self, action: str, window_id: str) -> bool:
        if not re.fullmatch(r"[0-9]+", str(window_id)):
            return False
        return self._command([self.niri, "msg", "action", action, "--id", str(window_id)])["ok"]

    def focus_window(self, window_id: str) -> bool:
        return self._window_action("focus-window", window_id)

    def close_window(self, window_id: str) -> bool:
        return self._window_action("close-window", window_id)

    def open_app(self, name: str = "", desktop_id: str = "", command: str = "") -> dict:
        if desktop_id or (name and not command):
            target = (desktop_id or name).strip()
            if not target or target.startswith("-") or "/" in target:
                return {"ok": False, "error": "无效的应用 id"}
            # A launched app may inherit our pipes and outlive gtk-launch.
            return self._command([self.gtk_launch, target], detach=True)
        # Only direct callers of the legacy adapter can supply a command.
        # Tool calls always resolve an installed desktop entry first.
        try:
            argv = shlex.split(command)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        if not argv or not argv[0]:
            return {"ok": False, "error": "缺少应用名称"}
        if not shutil.which(argv[0]):
            return {"ok": False, "error": f"找不到命令：{argv[0]}"}
        return self._command([self.niri, "msg", "action", "spawn", "--", *argv])

    def open_url(self, url: str) -> dict:
        return self._command([self.xdg_open, url])

    def type_text(self, text: str) -> dict:
        return self._command([self.wtype, "-"], input_text=text)

    def press_key(self, key: str) -> dict:
        return self._command([self.wtype, "-k", key])

    def clipboard_snapshot(self) -> str:
        """Only replace a clipboard that can be restored as plain text."""
        if not shutil.which(self.wl_copy):
            raise RuntimeError("无法恢复剪贴板")
        offered = self._read([self.wl_paste, "--list-types"])
        types = {line.partition(";")[0].strip().lower() for line in offered.splitlines()}
        if not types or not types <= {"text/plain", "text", "string", "utf8_string"}:
            raise RuntimeError("剪贴板包含无法恢复的格式")
        return self.clipboard_get()

    def clipboard_get(self) -> str:
        return self._read([self.wl_paste, "--no-newline", "--type", "text"])

    def clipboard_set(self, text: str) -> dict:
        return self._command([self.wl_copy], input_text=text, detach=True, timeout=10)

    def audio_devices(self) -> dict:
        """Return the daemon's sink records without truncating pactl JSON."""
        try:
            items = json.loads(self._read([self.pactl, "-f", "json", "list", "sinks"]))
            if not isinstance(items, list):
                raise ValueError("pactl sinks 应返回数组")
            sinks = []
            for item in items:
                if not isinstance(item, dict) or not item.get("name"):
                    raise ValueError("缺少音频输出设备名称")
                volumes = item.get("volume")
                channel = next(iter(volumes.values()), {}) if isinstance(volumes, dict) else {}
                sinks.append({
                    "id": item.get("index"),
                    "name": item["name"],
                    "description": item.get("description") or item["name"],
                    "mute": bool(item.get("mute")),
                    "volume": channel.get("value_percent", "") if isinstance(channel, dict) else "",
                })
            default = self._read([self.pactl, "get-default-sink"]).strip() if sinks else ""
            return {"sinks": sinks, "default": default}
        except (RuntimeError, ValueError) as exc:
            return {"sinks": [], "default": "", "error": str(exc)}

    def list_audio(self) -> list[AudioSink]:
        devices = self.audio_devices()
        if devices.get("error"):
            raise RuntimeError(devices["error"])
        sinks = []
        for sink in devices["sinks"]:
            percent = str(sink["volume"]).removesuffix("%")
            sinks.append(AudioSink(name=sink["name"], description=sink["description"],
                                   default=sink["name"] == devices["default"],
                                   volume=int(percent) if percent.isdecimal() else 0,
                                   muted=sink["mute"]))
        return sinks

    def set_volume(self, percent: int) -> dict:
        return self._command(volume_command(percent, self.pactl))
