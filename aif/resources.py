"""Device-scoped leases held for the lifetime of a capability handler."""
from __future__ import annotations

import fcntl
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Iterator

from .desktop.tools import DESKTOP_TOOLS


_TRANSFER = frozenset({"send_file_to_device", "pull_file_from_device",
                       "receive_files_from_phone"})


def capability_resources(name: str) -> tuple[str, ...]:
    if name == "app_task":
        # Backend selection and fallback happen in the adapter rather than
        # trusting request arguments to declare the resource being mutated.
        return ("android", "desktop")
    if name.startswith(("android_", "mcp__mobile__")):
        return ("android",)
    if name in DESKTOP_TOOLS:
        resource = DESKTOP_TOOLS[name].resource
        return (resource,) if resource else ()
    if name in ("create_document", "annotate_document") or name.startswith("office_"):
        return ("desktop",)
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
