"""Opt-in desktop observation. Passive frames cannot authorize UI actions."""
from __future__ import annotations

import copy
import io
import secrets
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass

from ..desktop.protocol import MAX_NODES, finite_number
from ..desktop.runtime import DesktopRuntime
from ..platform.linux import graphical_env
from ..surfaces.clipboard import is_secret


@dataclass(frozen=True)
class _Watch:
    id: str
    backend: str
    target: str
    interval: float
    limit: int
    screen: bool

    def sources(self) -> tuple[str, ...]:
        return (("window",) + (("ui",) if self.backend != "windows" else ())
                + (("screen",) if self.screen else ()))


def _capture_frame() -> bytes:
    """Request a reduced image on stdout. No screenshot is written to disk."""
    return subprocess.run(
        ["grim", "-s", "0.25", "-t", "ppm", "-"], env=graphical_env(),
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        check=True, timeout=3).stdout


def _thumbnail(frame):
    from PIL import Image
    if isinstance(frame, Image.Image):
        return frame.resize((64, 36), Image.Resampling.BOX).convert("RGB")
    with Image.open(io.BytesIO(frame)) as image:
        return _thumbnail(image)


def _screen_change(before, after) -> dict | None:
    """Report only the fraction and normalized bounding box of changed samples."""
    from PIL import ImageChops
    if before is None:
        return {"changed_fraction": 1.0, "region": [0, 0, 1, 1]}
    red, green, blue = ImageChops.difference(before, after).split()
    peak = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    mask = peak.point(lambda level: 255 if level >= 12 else 0)
    box = mask.getbbox()
    if box is None:
        return None
    w, h = after.size
    x, y, right, bottom = box
    return {"changed_fraction": round(mask.histogram()[255] / (w * h), 4),
            "region": [x / w, y / h, right / w, bottom / h]}


def _label(value) -> str:
    text = str(value or "")
    return "" if is_secret(text) else text[:128]


def _focused(windows: list[dict]) -> dict | None:
    for win in windows:
        if win.get("is_focused", win.get("focused")):
            return {"id": str(win.get("id", ""))[:80],
                    "app_id": _label(win.get("app_id")), "title": _label(win.get("title")),
                    **({"pid": win["pid"]} if type(win.get("pid")) is int else {})}
    return None


def _public_node(node: dict) -> dict:
    """Allowlist display metadata. Editable content never enters a passive stream."""
    role = node["role"]
    row = dict(id=node["id"], parent=node.get("parent", ""), role=role,
               object_name=_label(node.get("object_name")), enabled=node["enabled"],
               focused=node.get("focused", False), actions=list(node["actions"]))
    if (role not in {"textbox", "text", "entry", "editable text", "combo box"}
            and "set_text" not in row["actions"]):
        row["name"] = _label(node.get("name"))
    if "checked" in node:
        row["checked"] = node["checked"]
    if finite_number(node.get("value")):
        row["value"] = node["value"]
    bounds = node.get("bounds")
    if isinstance(bounds, dict):
        row["bounds"] = {field: bounds[field] for field in ("x", "y", "width", "height")
                         if finite_number(bounds.get(field))}
    return row


@dataclass
class _Tree:
    nodes: dict[str, dict]
    meta: dict

    @classmethod
    def from_sample(cls, frame: dict):
        return cls({n["id"]: _public_node(n) for n in frame["nodes"]},
                   {k: frame[k] for k in ("truncated", "writable") if k in frame})

    def diff(self, before: _Tree | None, revision: int) -> tuple[str, dict] | None:
        current = self.nodes
        if before is None:
            return "ui.snapshot", dict(self.meta, revision=revision, nodes=list(current.values()))
        old = before.nodes
        added = [node for key, node in current.items() if key not in old]
        updated = [node for key, node in current.items() if key in old and node != old[key]]
        removed = [key for key in old if key not in current]
        reordered = list(old) != list(current)
        if not reordered and not updated and self.meta == before.meta:
            return None
        body = dict(self.meta, base_revision=revision - 1, revision=revision,
                    added=added, updated=updated, removed=removed)
        if reordered:
            body["order"] = list(current)
        return "ui.delta", body

    def summary(self, revision: int) -> dict:
        # Bound prompt cost regardless of the size of the subscribed tree.
        nodes = sorted(self.nodes.values(), key=lambda n: (not n["focused"], not n["actions"]))
        fields = ("role", "object_name", "name", "enabled", "focused", "checked")
        return dict(self.meta, revision=revision, count=len(nodes),
                    controls=[{k: n[k] for k in fields if k in n} for n in nodes[:10]])


class DesktopWatch:
    """One bounded worker per sensor. A slow AT-SPI scan never delays audio or focus events.

    emit must enqueue events without blocking. The condition protects generation changes
    and delivery only. No platform calls run under it.
    """

    def __init__(self, desktop: DesktopRuntime, config: Callable[[], dict], *,
                 emit: Callable[[str, dict], None], windows: Callable[[], list[dict]],
                 capture_frame: Callable[[], object] | None = None):
        self._desktop, self._config, self._emit = desktop, config, emit
        self._windows, self._frame = windows, capture_frame or _capture_frame
        self._condition = threading.Condition()
        self._workers: dict[str, threading.Thread] = {}
        self._active: _Watch | None = None
        self._closed = False
        self._context: dict = {}

    def _allowed(self, screen: bool) -> bool:
        try:
            cfg = self._config()
            cc = cfg.get("computer_control", {})
            return bool(cfg.get("enabled", True) and cfg.get("realtime", {}).get("enabled", True)
                        and cc.get("enabled", True) and cc.get("allow_windows", True)
                        and (not screen or (cc.get("allow_translate", True)
                             and cfg.get("translation", {}).get("enabled", True))))
        except Exception:
            return False

    def start(self, *, backend: str = "windows", target: str = "", interval_ms: int = 500,
              max_nodes: int = 300, screen: bool = False) -> str:
        if (backend not in ("windows", "atspi", "qtquick") or not isinstance(target, str)
                or len(target) > 256 or "\x00" in target
                or (bool(target) if backend == "windows" else not target.strip())
                or type(interval_ms) is not int or not 100 <= interval_ms <= 60_000
                or type(max_nodes) is not int or not 1 <= max_nodes <= MAX_NODES
                or type(screen) is not bool):
            raise ValueError("Invalid watch backend, target, interval, limit or screen option.")
        if not self._allowed(screen):
            raise PermissionError("Desktop observation disabled.")
        watch = _Watch(secrets.token_urlsafe(9), backend, target, interval_ms / 1000, max_nodes, screen)
        with self._condition:
            if self._closed:
                raise RuntimeError("Watch closed.")
            self._active = watch
            self._context = {"backend": backend, "target": target}
            # Subscription acknowledgement must precede even the fastest sensor.
            self._emit("watch.started", dict(watch_id=watch.id, backend=backend, target=target,
                                             interval_ms=interval_ms, max_nodes=max_nodes, screen=screen))
            for source in watch.sources():
                if source not in self._workers:
                    worker = threading.Thread(target=self._run, args=(source,),
                                              name=f"clavis-watch-{source}", daemon=True)
                    self._workers[source] = worker
                    worker.start()
            self._condition.notify_all()
        return watch.id

    def stop(self) -> None:
        with self._condition:
            self._active = None
            self._context = {}
            self._condition.notify_all()

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self.stop()

    def context(self) -> dict:
        with self._condition:
            watch = self._active
        if not watch or not self._current(watch):
            return {}
        with self._condition:
            return copy.deepcopy(self._context) if self._active is watch else {}

    def _current(self, watch: _Watch) -> bool:
        allowed = self._allowed(watch.screen)
        with self._condition:
            if self._active is not watch:
                return False
            if not allowed:
                self.stop()
                self._emit("watch.error", dict(watch_id=watch.id, source="watch", code="forbidden"))
                return False
            return True

    def _run(self, source: str) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or
                                         (self._active and source in self._active.sources()))
                if self._closed:
                    return
                watch = self._active
            self._poll(source, watch)

    def _poll(self, source: str, watch: _Watch) -> None:
        previous, last_error, revision = None, None, 0
        first = True
        while self._current(watch):
            change = error = None
            try:
                if source == "window":
                    sample = _focused(self._windows())
                    if first or sample != previous:
                        change = "desktop.window", {"window": sample}
                        context = sample
                elif source == "screen":
                    sample = _thumbnail(self._frame())
                    context = _screen_change(previous, sample)
                    if context:
                        change = "screen.changed", context
                else:
                    frame = self._desktop.sample(backend=watch.backend, target=watch.target,
                                                 max_nodes=watch.limit)
                    if not frame["ok"]:
                        error = frame.get("code") or "unavailable"
                    else:
                        sample = _Tree.from_sample(frame)
                        change = sample.diff(previous, revision + 1)
                        if change:
                            revision += 1
                            context = sample.summary(revision)
            except Exception:
                error = "unavailable"
            # Check the live permission flags after long reads as well.
            if not self._current(watch):
                return
            with self._condition:
                if self._active is not watch:
                    return
                if error:
                    self._context.pop(source, None)
                    first, previous = True, None
                    if error != last_error:
                        self._emit("watch.error", dict(watch_id=watch.id, source=source, code=error))
                elif change:
                    first, previous = False, sample
                    self._context[source] = context
                    event, payload = change
                    self._emit(event, dict(payload, watch_id=watch.id, backend=watch.backend,
                                           target=watch.target))
                last_error = error
                # Fixed delay avoids catch-up bursts after a slow frame.
                if self._condition.wait_for(lambda: self._active is not watch,
                                            timeout=max(1.0, watch.interval) if error else watch.interval):
                    return
