"""Streaming routes: SSE push and long-poll (stage B final migration)."""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from typing import Callable

from .http_router import HttpRouter, HttpResponse, StreamResponse, json_response


@dataclass
class StreamRouteDependencies:
    snapshot: Callable[[], dict]
    events_after: Callable[[int], tuple[list[dict], int]]
    cursor: Callable[[], int]
    version: str
    replay: Callable[[int], tuple[list[dict], int, bool]] | None = None
    stopping: threading.Event | None = None


def _sse_frame(value: dict) -> bytes:
    return (f"id: {value['cursor']}\ndata: "
            + json.dumps(value, ensure_ascii=False) + "\n\n").encode("utf-8")


def _parse_cursor(raw: str) -> int | None:
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if 0 <= value <= 2**63 - 1 else None


def register_stream_routes(router: HttpRouter, deps: StreamRouteDependencies) -> None:
    stopping = deps.stopping if deps.stopping is not None else threading.Event()

    def stream(request):
        raw_cursor = request.header("Last-Event-ID") or request.query_one("cursor")

        def write(out: Callable[[bytes], None]) -> None:
            if stopping.is_set():
                return
            def reset_snapshot(*, reset: bool) -> int:
                snapshot = deps.snapshot()
                cursor = int(snapshot["cursor"]) if "cursor" in snapshot else deps.cursor()
                out(_sse_frame({"version": deps.version, "type": "snapshot",
                                "data": snapshot, "cursor": cursor, "reset": reset}))
                return cursor

            cursor = _parse_cursor(raw_cursor)
            if cursor is None:
                cursor = reset_snapshot(reset=bool(raw_cursor))
            deadline = time.monotonic() + 300
            while not stopping.is_set() and time.monotonic() < deadline:
                if deps.replay is not None:
                    events, next_cursor, reset = deps.replay(cursor)
                    if reset:
                        cursor = reset_snapshot(reset=True)
                        continue
                else:
                    events, next_cursor = deps.events_after(cursor)
                if events:
                    snapshot = deps.snapshot()
                    for event in events:
                        if stopping.is_set():
                            return
                        out(_sse_frame({"version": deps.version, "type": "turn",
                                        "kind": event.get("kind", "turn"),
                                        "data": event["payload"], "seq": event["seq"],
                                        "cursor": event["seq"], "snapshot": snapshot}))
                    cursor = next_cursor
                    continue
                out(b": keepalive\n\n")
                stopping.wait(0.3)

        return HttpResponse(200, StreamResponse({
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-cache", "Connection": "keep-alive"}, write))

    def wait(request):
        if stopping.is_set():
            return json_response({"ok": False, "error": "agent is stopping"}, status=503)
        try:
            since = int(request.query_one("since", "0") or 0)
        except ValueError:
            since = 0
        after = _parse_cursor(request.query_one("cursor"))
        snapshot = deps.snapshot()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if after is not None and "cursor" in snapshot:
                changed = snapshot["cursor"] != after
            else:
                changed = int(snapshot.get("generation") or 0) > since
            if changed:
                break
            if stopping.wait(0.1):
                return json_response({"ok": False, "error": "agent is stopping"}, status=503)
            snapshot = deps.snapshot()
        return json_response(snapshot)

    router.add("GET", "/v1/interaction/stream", stream)
    router.add("GET", "/v1/interaction/wait", wait)
