from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from aif.interaction.bus import DurableEventBus
from aif.terminal.http_router import HttpRouter, StreamResponse, json_response
from aif.terminal.stream_routes import (
    StreamRouteDependencies, register_stream_routes,
)


class StreamRouteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.bus = DurableEventBus(Path(temp.name) / "events.sqlite3")
        for kind in ("turn", "turn_completed", "turn", "turn_completed"):
            self.bus.publish(kind, {"id": 1})
        self.router = HttpRouter()
        self.stopping = threading.Event()
        register_stream_routes(self.router, StreamRouteDependencies(
            snapshot=lambda: {"ok": True, "generation": 4, "cursor": self.bus.cursor()},
            events_after=self.bus.read_after, cursor=self.bus.cursor,
            version="aip.v1", replay=self.bus.replay_page, stopping=self.stopping))

    def _read_frames(self, target, limit, headers=None):
        class EnoughFrames(Exception):
            pass

        response = self.router.dispatch("GET", target, headers or {}, lambda: {})
        frames = []

        def write(data):
            lines = data.decode("utf-8").splitlines()
            if not lines[0].startswith("id: "):
                self.fail("expected a stream frame, received only a keepalive")
            frames.append((lines[0][4:], json.loads(lines[1][6:])))
            if len(frames) >= limit:
                raise EnoughFrames

        with self.assertRaises(EnoughFrames):
            response.body.write(write)
        return frames

    def test_stream_response_type(self):
        response = self.router.dispatch("GET", "/v1/interaction/stream", {}, lambda: {})
        self.assertEqual(response.status, 200)
        self.assertIsInstance(response.body, StreamResponse)
        self.assertIn("text/event-stream", response.body.headers["Content-Type"])

    def test_wait_returns_snapshot(self):
        response = self.router.dispatch("GET", "/v1/interaction/wait?since=3", {}, lambda: {})
        self.assertIsInstance(response, type(json_response({})))
        self.assertEqual(response.body["generation"], 4)

    def test_reconnection_replays_each_event_with_its_own_cursor(self):
        frames = self._read_frames("/v1/interaction/stream?cursor=0", 2,
                                   {"Last-Event-ID": "2"})
        self.assertEqual([key for key, _ in frames], ["3", "4"])
        self.assertEqual([data["cursor"] for _, data in frames], [3, 4])
        self.assertEqual(frames[-1][1]["kind"], "turn_completed")

    def test_pruned_or_future_cursor_rebuilds_snapshot(self):
        self.bus.trim(keep=2)
        for stale_cursor in (1, 99):
            with self.subTest(cursor=stale_cursor):
                frames = self._read_frames(
                    f"/v1/interaction/stream?cursor={stale_cursor}", 1)
                sequence, snapshot = frames[0]
                self.assertEqual(sequence, "4")
                self.assertEqual(snapshot["type"], "snapshot")
                self.assertTrue(snapshot["reset"])

    def test_wait_cursor_observes_completion_without_new_turn(self):
        response = self.router.dispatch(
            "GET", "/v1/interaction/wait?since=4&cursor=3", {}, lambda: {})
        self.assertEqual(response.body["generation"], 4)
        self.assertEqual(response.body["cursor"], 4)

    def test_shutdown_stops_an_open_stream_and_rejects_long_poll(self):
        response = self.router.dispatch("GET", "/v1/interaction/stream", {}, lambda: {})
        keepalive = threading.Event()

        def write(chunk):
            if chunk.startswith(b": keepalive"):
                keepalive.set()

        worker = threading.Thread(target=response.body.write, args=(write,), daemon=True)
        worker.start()
        try:
            self.assertTrue(keepalive.wait(1))
        finally:
            self.stopping.set()
            worker.join(1)
        self.assertFalse(worker.is_alive())
        wait = self.router.dispatch("GET", "/v1/interaction/wait?since=4", {}, lambda: {})
        self.assertEqual(wait.status, 503)


if __name__ == "__main__":
    unittest.main()
