"""Composition-root lifecycle: deterministic reverse-order shutdown."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable

log = logging.getLogger("aif.terminal.lifecycle")


@dataclass
class _Resource:
    name: str
    close: Callable[[], bool | None]


class Lifecycle:
    """Resources are closed in reverse registration order.

    Registration order should mirror creation order (infrastructure first,
    transport last); closing then follows the reverse dependency direction.
    """

    def __init__(self):
        self._resources: list[_Resource] = []
        self.results: list[dict] = []
        self._closed = False

    def add(self, name: str, close: Callable[[], bool | None]) -> None:
        self._resources.append(_Resource(name, close))

    def close(self) -> list[dict]:
        if self._closed:
            return self.results
        self._closed = True
        self.results = []
        for resource in reversed(self._resources):
            try:
                if resource.close() is False:
                    raise RuntimeError("resource did not stop before the deadline")
                self.results.append({"name": resource.name, "ok": True})
            except Exception as error:
                log.warning("shutdown failed for %s: %s", resource.name, error)
                self.results.append({"name": resource.name, "ok": False,
                                     "error": str(error)})
        return self.results
