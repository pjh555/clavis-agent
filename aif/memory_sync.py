"""Automatic pull-based memory synchronization between Clavis devices.

Peers expose the authenticated `/v1/aif/memory/export` endpoint.  Each device
pulls and imports records; conflict handling remains in MemoryHub (higher
confidence wins).  Pull-only avoids update loops.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable

from .memory_hub import MemoryHub


class MemorySync:
    def __init__(self, path: str | Path | MemoryHub, *, peers: Iterable[str],
                 token: str = "", interval: float = 300.0,
                 fetch: Callable[[str], dict] | None = None):
        self.hub = path if isinstance(path, MemoryHub) else MemoryHub(path)
        self.peers = tuple(str(item).rstrip("/") for item in peers if str(item).strip())
        self.token = str(token or "")
        self.interval = max(30.0, float(interval))
        self.fetch = fetch
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last: dict[str, Any] = {}

    def _fetch(self, peer: str) -> dict:
        if self.fetch is not None:
            return self.fetch(peer)
        query = urllib.parse.urlencode({"limit": 10000})
        request = urllib.request.Request(
            peer + "/v1/aif/memory/export?" + query,
            headers={"Authorization": f"Bearer {self.token}"} if self.token else {})
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))

    def sync_once(self) -> dict:
        imported = conflicts = skipped = 0
        errors = []
        for peer in self.peers:
            if self._stop.is_set():
                break
            try:
                payload = self._fetch(peer)
                if self._stop.is_set():
                    break
                result = self.hub.import_records(payload.get("records") or [])
                imported += int(result.get("imported") or 0)
                conflicts += int(result.get("conflicts") or 0)
                skipped += int(result.get("skipped") or 0)
            except Exception as error:
                errors.append({"peer": peer, "error": str(error)[:300]})
        self.last = {"imported": imported, "conflicts": conflicts,
                     "skipped": skipped, "errors": errors,
                     "peers": len(self.peers), "ts": time.time()}
        return self.last

    def start(self) -> None:
        if self._thread is not None or not self.peers:
            return

        def run() -> None:
            while not self._stop.is_set():
                self.sync_once()
                self._stop.wait(self.interval)

        self._thread = threading.Thread(target=run, name="clavis-memory-sync",
                                        daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.stop()

    def stop(self, timeout: float = 3.0) -> bool:
        """Report a blocked fetch so the daemon keeps its dependencies alive."""
        self._stop.set()
        if self._thread is None:
            return True
        self._thread.join(timeout=timeout)
        return not self._thread.is_alive()
