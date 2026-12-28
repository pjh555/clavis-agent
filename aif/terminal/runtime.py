"""Single composition root for terminal-owned runtime objects.

Replaces module-global singletons with one lazily-created, explicitly-owned
registry.  Domain code depends only on ports; this object is the only place
that knows how to build and close terminal adapters.
"""
from __future__ import annotations

import threading
from typing import Any, Callable, TypeVar

from .database import DatabaseRegistry

T = TypeVar("T")


class AgentRuntime:
    def __init__(self):
        self._factories: dict[str, Callable[[], Any]] = {}
        self._instances: dict[str, Any] = {}
        self._ready = threading.Condition()
        self._building: dict[str, int] = {}
        self._closed = False
        self.databases = DatabaseRegistry()

    def register(self, name: str, factory: Callable[[], T]) -> Callable[[], T]:
        """Register a service and return a getter that shares get() ownership."""
        with self._ready:
            if self._closed:
                raise RuntimeError("agent runtime is closed")
            if name in self._instances or name in self._building:
                raise RuntimeError(f"cannot re-register initialized runtime: {name}")
            self._factories[name] = factory
        return lambda: self.get(name)

    def get(self, name: str) -> Any:
        with self._ready:
            while name in self._building and not self._closed:
                if self._building[name] == threading.get_ident():
                    raise RuntimeError(f"circular service dependency: {name}")
                self._ready.wait()
            if self._closed:
                raise RuntimeError("agent runtime is closed")
            if name in self._instances:
                return self._instances[name]
            if name not in self._factories:
                raise KeyError(f"unregistered runtime: {name}")
            self._building[name] = threading.get_ident()
            factory = self._factories[name]

        # Run slow constructors outside the lock. Only callers of this service wait.
        try:
            instance = factory()
            with self._ready:
                if not self._closed:
                    self.databases.register_tree(name, instance)
                    self._instances[name] = instance
                    return instance
        finally:
            with self._ready:
                del self._building[name]
                self._ready.notify_all()
        close = getattr(instance, "close", None)
        if callable(close):
            close()
        raise RuntimeError("agent runtime closed during initialization")

    def peek(self, name: str) -> Any | None:
        """Return an already-created instance without creating it."""
        with self._ready:
            return self._instances.get(name)

    def names(self) -> list[str]:
        with self._ready:
            return sorted(self._factories)

    def close(self, *, drained: set[str] | None = None) -> list[str]:
        with self._ready:
            if self._closed:
                return []
            self._closed = True
            self._ready.notify_all()
            instances = list(self._instances.items())
            self._instances.clear()
        closed = []
        for name, instance in reversed(instances):
            close = getattr(instance, "close", None)
            if callable(close) and not (drained and name in drained):
                try:
                    close()
                except Exception:
                    pass
            closed.append(name)
        self.databases.close_all()
        return closed
