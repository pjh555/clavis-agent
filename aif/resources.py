"""Device-scoped leases held for the lifetime of a capability handler."""
from __future__ import annotations

import fcntl
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Iterator


_DESKTOP = frozenset({
    "desktop_ui_action", "desktop_ui_tree",
    "open_app", "open_url", "focus_window", "close_window", "toggle_fullscreen",
    "focus_monitor", "move_window_to_monitor", "type_text", "press_key", "key_combo",
    "desktop_move", "desktop_click", "read_focused_app_text", "get_clipboard",
    "set_clipboard", "create_document", "annotate_document",
})
_AUDIO = frozenset({"set_audio_volume", "set_default_audio_device"})
_TRANSFER = frozenset({"send_file_to_device", "pull_file_from_device",
                       "receive_files_from_phone"})


def capability_resources(name: str) -> tuple[str, ...]:
    if name == "app_task":
        # Backend selection and fallback happen in the adapter rather than
        # trusting request arguments to declare the resource being mutated.
        return ("android", "desktop")
    if name.startswith(("android_", "mcp__mobile__")):
        return ("android",)
    if name in _DESKTOP or name.startswith("office_"):
        return ("desktop",)
    if name in _AUDIO:
        return ("audio",)
    if name in _TRANSFER:
        return ("transfer",)
    return ()


class ResourceArbiter:
    def __init__(self, directory: Path):
        self.directory = directory.resolve()

    @contextmanager
    def acquire(self, capability: str) -> Iterator[tuple[str, ...]]:
        """Yield the conflicting resource, or an empty tuple when admitted."""
        resources = capability_resources(capability)
        if not resources:
            yield ()
            return
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with ExitStack() as leases:
            for resource in sorted(resources):
                lock = leases.enter_context((self.directory / resource).open("a+b"))
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    leases.close()
                    yield (resource,)
                    return
            yield ()
