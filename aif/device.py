"""Device identity and session fabric (part of L2)."""
from __future__ import annotations

import json
import os
import platform
import socket
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path

from .events import EventStore
from .protocol import TerminalKind, new_id


def detect_terminal() -> TerminalKind:
    explicit = str(os.environ.get("AIF_TERMINAL") or "").strip().lower()
    if explicit:
        try:
            return TerminalKind(explicit)
        except ValueError:
            pass
    if os.environ.get("AIF_XR_SESSION") or os.environ.get("XR_RUNTIME_JSON"):
        return TerminalKind.XR
    if os.environ.get("ANDROID_ROOT") or os.environ.get("DROIDLOOM_SERIAL"):
        return TerminalKind.MOBILE
    if os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"):
        return TerminalKind.DESKTOP
    return TerminalKind.HEADLESS


@dataclass
class DeviceIdentity:
    device_id: str
    name: str
    terminal: TerminalKind
    platform: str


class DeviceFabric:
    """Stable local identity plus cross-device session records.

    The identity file lives under the agent state directory (0600).  A later
    revision will bind it to a hardware-backed key, but the API is already the
    one the fleet layer needs.
    """

    def __init__(self, store: EventStore, state_dir: str | Path, *,
                 name: str = "", terminal: TerminalKind | None = None):
        self.store = store
        self.state_dir = Path(state_dir).expanduser()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.identity_path = self.state_dir / "device.json"
        self._lock = threading.RLock()
        self.identity = self._load(name=name, terminal=terminal)
        self.store.upsert_device(
            self.identity.device_id, name=self.identity.name,
            terminal=self.identity.terminal, platform=self.identity.platform,
            meta={"hostname": socket.gethostname(), "machine": platform.machine()},
        )

    def _load(self, *, name: str, terminal: TerminalKind | None) -> DeviceIdentity:
        with self._lock:
            data = {}
            try:
                data = json.loads(self.identity_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            terminal_value = terminal or TerminalKind(str(data.get("terminal") or detect_terminal().value))
            identity = DeviceIdentity(
                device_id=str(data.get("device_id") or ("dev_" + uuid.uuid4().hex[:16])),
                name=str(name or data.get("name") or socket.gethostname() or "aether-device"),
                terminal=terminal_value,
                platform=str(data.get("platform") or f"{platform.system().lower()}-{platform.machine()}"),
            )
            if not self.identity_path.exists():
                self.identity_path.write_text(json.dumps({
                    "device_id": identity.device_id,
                    "name": identity.name,
                    "terminal": identity.terminal.value,
                    "platform": identity.platform,
                }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                os.chmod(self.identity_path, 0o600)
            return identity

    def ensure_session(self, session_id: str = "", *, title: str = "") -> str:
        session_id = str(session_id or "").strip() or new_id("ses")
        self.store.upsert_session(
            session_id, device_id=self.identity.device_id,
            terminal=self.identity.terminal, title=title,
        )
        return session_id

    def list_devices(self) -> list[dict]:
        return self.store.list_devices()

    def heartbeat(self, meta: dict | None = None) -> None:
        self.store.upsert_device(
            self.identity.device_id, name=self.identity.name,
            terminal=self.identity.terminal, platform=self.identity.platform,
            meta=meta or {},
        )
