"""Single composition root for terminal-owned runtime objects.

Replaces module-global singletons with one lazily-created, explicitly-owned
registry.  Domain code depends only on ports; this object is the only place
that knows how to build and close terminal adapters.
"""
from __future__ import annotations

import threading
from typing import Any, Callable

from .database import DatabaseRegistry


class AgentRuntime:
    def __init__(self):
        self._factories: dict[str, Callable[[], Any]] = {}
        self._instances: dict[str, Any] = {}
        self._lock = threading.RLock()
        self._build_locks: dict[str, threading.Lock] = {}
        self._closed = False
        self.databases = DatabaseRegistry()

    def register(self, name: str, factory: Callable[[], Any]) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("agent runtime is closed")
            if name in self._instances:
                raise RuntimeError(f"cannot re-register initialized runtime: {name}")
            self._factories[name] = factory

    def get(self, name: str) -> Any:
        with self._lock:
            if self._closed:
                raise RuntimeError("agent runtime is closed")
            instance = self._instances.get(name)
            if instance is not None:
                return instance
            factory = self._factories.get(name)
            if factory is None:
                raise KeyError(f"unregistered runtime: {name}")
            build_lock = self._build_locks.setdefault(name, threading.Lock())
        # Construct outside the global lock so a slow factory (plugin scan,
        # database schema) does not serialize unrelated requests.
        with build_lock:
            with self._lock:
                if self._closed:
                    raise RuntimeError("agent runtime is closed")
                instance = self._instances.get(name)
                if instance is not None:
                    return instance
            instance = factory()
            with self._lock:
                if not self._closed:
                    self._instances[name] = instance
                    self.databases.register_tree(name, instance)
                    return instance
            close = getattr(instance, "close", None)
            if callable(close):
                close()
            raise RuntimeError("agent runtime closed during initialization")

    def peek(self, name: str) -> Any | None:
        """Return an already-created instance without creating it."""
        with self._lock:
            return self._instances.get(name)

    def names(self) -> list[str]:
        with self._lock:
            return sorted(self._factories)

    def close(self) -> list[str]:
        with self._lock:
            if self._closed:
                return []
            self._closed = True
            instances = list(self._instances.items())
            self._instances.clear()
        closed = []
        for name, instance in reversed(instances):
            close = getattr(instance, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
            closed.append(name)
        self.databases.close_all()
        return closed
