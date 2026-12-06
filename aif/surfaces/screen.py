"""L1/L2 screen surface primitives.

The shell owns region *selection* (it is a layer-shell surface), while the
runtime owns region *capture*.  Keeping capture here means the same code path
works for a QML lens, a CLI and a future XR terminal.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_GEOMETRY = re.compile(r"^(?P<w>\d{1,5})x(?P<h>\d{1,5})(?:\+(?P<x>-?\d{1,6})\+(?P<y>-?\d{1,6}))?$")


def parse_geometry(value: str) -> dict[str, int]:
    """Parse ``WxH+X+Y`` (the format emitted by RegionSelectionService)."""
    match = _GEOMETRY.match(str(value or "").strip())
    if not match:
        return {}
    result = {
        "width": int(match.group("w")),
        "height": int(match.group("h")),
        "x": int(match.group("x") or 0),
        "y": int(match.group("y") or 0),
    }
    if result["width"] <= 0 or result["height"] <= 0:
        return {}
    return result


@dataclass
class ScreenRegion:
    x: int = 0
    y: int = 0
    width: int = 0
    height: int = 0
    space: str = "SCREEN"
    screen: str = ""

    @property
    def geometry(self) -> str:
        if self.width and self.height:
            return f"{self.width}x{self.height}+{self.x}+{self.y}"
        return ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "x": self.x, "y": self.y, "width": self.width, "height": self.height,
            "space": self.space, "screen": self.screen, "geometry": self.geometry,
        }

    @classmethod
    def from_geometry(cls, value: str, *, screen: str = "") -> "ScreenRegion":
        parsed = parse_geometry(value)
        return cls(screen=screen, **parsed) if parsed else cls(screen=screen)


@dataclass
class ScreenCapture:
    """Capture one screen region to a private PNG file."""

    state_dir: str | Path
    grim: str = "grim"
    timeout: int = 20
    keep: int = 24
    _counter: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        self.state_dir = Path(self.state_dir).expanduser()
        self.capture_dir = self.state_dir / "screens"
        self.capture_dir.mkdir(parents=True, exist_ok=True)

    def available(self) -> bool:
        return bool(shutil.which(self.grim))

    def _environment(self) -> dict[str, str]:
        """systemd user services often lack WAYLAND_DISPLAY; recover it."""
        env = os.environ.copy()
        runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        if Path(runtime).is_dir():
            env["XDG_RUNTIME_DIR"] = runtime
        if not env.get("WAYLAND_DISPLAY"):
            try:
                sockets = sorted(
                    item.name for item in Path(runtime).glob("wayland-*")
                    if not item.name.endswith(".lock"))
            except OSError:
                sockets = []
            if sockets:
                env["WAYLAND_DISPLAY"] = sockets[0]
        return env

    def capture(self, geometry: str = "", *, screen: str = "", label: str = "capture") -> dict:
        if not self.available():
            return {"ok": False, "error": "截图需要 grim（Wayland）"}
        region = ScreenRegion.from_geometry(geometry, screen=screen)
        self._counter += 1
        safe_label = re.sub(r"[^a-z0-9_-]+", "-", str(label).lower())[:32] or "capture"
        path = self.capture_dir / f"{safe_label}-{int(time.time() * 1000)}-{self._counter}.png"
        command = [self.grim]
        if region.geometry:
            # grim expects "x,y WxH"; RegionSelectionService emits "WxH+X+Y".
            command += ["-g", f"{region.x},{region.y} {region.width}x{region.height}"]
        command.append(str(path))
        try:
            completed = subprocess.run(command, capture_output=True, text=True,
                                       timeout=max(3, int(self.timeout)),
                                       env=self._environment())
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as error:
            return {"ok": False, "error": f"截图失败：{error}"}
        if completed.returncode != 0 or not path.is_file():
            detail = (completed.stderr or completed.stdout or "grim 没有生成文件").strip()
            return {"ok": False, "error": detail[:800]}
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        self._trim()
        stat = path.stat()
        return {
            "ok": True,
            "path": str(path),
            "screen": region.screen,
            "region": region.to_dict(),
            "bytes": stat.st_size,
            "mime": "image/png",
        }

    def _trim(self) -> None:
        try:
            files = sorted(self.capture_dir.glob("*.png"), key=lambda item: item.stat().st_mtime)
        except OSError:
            return
        for stale in files[:max(0, len(files) - max(1, int(self.keep)))]:
            try:
                stale.unlink()
            except OSError:
                pass
