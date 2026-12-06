"""Android / Droidloom platform adapter (ADB transport)."""
from __future__ import annotations

import subprocess
from typing import Sequence

from .base import PlatformAdapter, WindowInfo


class AndroidPlatform(PlatformAdapter):
    def __init__(self, serial: str = "", adb: str = "adb", timeout: int = 20):
        self.serial = serial
        self.adb = adb
        self.timeout = timeout

    def id(self) -> str:
        return "android.adb"

    def _run(self, args: Sequence[str]) -> subprocess.CompletedProcess:
        command = [self.adb]
        if self.serial:
            command += ["-s", self.serial]
        command += [str(a) for a in args]
        return subprocess.run(command, capture_output=True, text=True, timeout=self.timeout)

    def environment(self) -> dict:
        try:
            result = self._run(["devices"])
            connected = any(line.strip() and "\tdevice" in line
                            for line in (result.stdout or "").splitlines()[1:])
            return {"android_connected": connected, "android_serial": self.serial}
        except (OSError, subprocess.SubprocessError):
            return {"android_connected": False, "android_serial": self.serial}

    def current_activity(self) -> str:
        try:
            result = self._run(["shell", "dumpsys", "activity", "activities"])
            for line in (result.stdout or "").splitlines():
                if "mResumedActivity" in line:
                    return line.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        return ""

    def list_windows(self) -> list[WindowInfo]:
        activity = self.current_activity()
        return [WindowInfo(id="android", title=activity, app_id=activity, focused=True)] if activity else []

    def focus_window(self, window_id: str) -> bool:
        return False

    def close_window(self, window_id: str) -> bool:
        try:
            return self._run(["shell", "am", "force-stop", window_id]).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def open_app(self, name: str = "", desktop_id: str = "", command: str = "") -> dict:
        package = desktop_id or name
        if not package:
            return {"ok": False, "error": "缺少 package/component"}
        try:
            result = self._run(["shell", "monkey", "-p", package, "-c",
                                "android.intent.category.LAUNCHER", "1"])
            return {"ok": result.returncode == 0, "stderr": (result.stderr or "")[:400]}
        except (OSError, subprocess.SubprocessError) as error:
            return {"ok": False, "error": str(error)}

    def open_url(self, url: str) -> dict:
        try:
            result = self._run(["shell", "am", "start", "-a", "android.intent.action.VIEW", "-d", url])
            return {"ok": result.returncode == 0, "stderr": (result.stderr or "")[:400]}
        except (OSError, subprocess.SubprocessError) as error:
            return {"ok": False, "error": str(error)}

    def type_text(self, text: str) -> dict:
        escaped = text.replace(" ", "%s")
        try:
            result = self._run(["shell", "input", "text", escaped])
            return {"ok": result.returncode == 0, "stderr": (result.stderr or "")[:400]}
        except (OSError, subprocess.SubprocessError) as error:
            return {"ok": False, "error": str(error)}

    def press_key(self, key: str) -> dict:
        keycodes = {"home": 3, "back": 4, "enter": 66, "tab": 61, "up": 19, "down": 20,
                    "left": 21, "right": 22, "power": 26}
        code = keycodes.get(str(key).lower(), key)
        try:
            result = self._run(["shell", "input", "keyevent", str(code)])
            return {"ok": result.returncode == 0, "stderr": (result.stderr or "")[:400]}
        except (OSError, subprocess.SubprocessError) as error:
            return {"ok": False, "error": str(error)}

    def tap(self, x: int, y: int) -> dict:
        try:
            result = self._run(["shell", "input", "tap", str(int(x)), str(int(y))])
            return {"ok": result.returncode == 0, "stderr": (result.stderr or "")[:400]}
        except (OSError, subprocess.SubprocessError) as error:
            return {"ok": False, "error": str(error)}

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> dict:
        try:
            result = self._run(["shell", "input", "swipe", str(int(x1)), str(int(y1)),
                                str(int(x2)), str(int(y2)), str(int(duration_ms))])
            return {"ok": result.returncode == 0, "stderr": (result.stderr or "")[:400]}
        except (OSError, subprocess.SubprocessError) as error:
            return {"ok": False, "error": str(error)}

    def clipboard_get(self) -> str:
        return ""

    def clipboard_set(self, text: str) -> dict:
        return {"ok": False, "error": "Android clipboard bridge is not implemented"}

    def list_audio(self):
        return []

    def set_volume(self, percent: int) -> dict:
        return {"ok": False, "error": "Android volume bridge is not implemented"}
