#!/usr/bin/env python3
"""Measure /stop to stopped on a real loopback WebSocket with a blocked fake model.

The benchmark exercises the transport and session, without microphone, model
network calls, inference or desktop input. Each cancelled model deliberately
tries to deliver one more delta and a final result.
"""
from __future__ import annotations

import argparse
import json
import math
import queue
import statistics
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aif.realtime.client import open_connection
from aif.realtime.session import RealtimeSession
from aif.realtime.transport import RealtimeServer, require_token
from aif.terminal.auth import TokenAuth


class ProtocolError(Exception):
    pass


def benchmark(rounds: int, auth: TokenAuth) -> dict:
    attempts = queue.Queue()
    retired = set()
    times = []
    report = {"rounds": rounds, "transport": "loopback_websocket", "model": "blocking_stub",
              "audio": False, "late_result_attempts": 0, "stale_events": 0}

    def model(turn, emit, context):
        if turn.text == "probe":
            return {"text": "fresh"}
        emit({"type": "delta", "text": turn.text})
        if not turn.cancelled.wait(5):
            raise TimeoutError("The model didn't receive cancellation")
        emit({"type": "delta", "text": "stale"})
        attempts.put(turn.id)
        return {"text": "stale"}

    def factory():
        return RealtimeSession(model, audio_factory=None,
                               watch_factory=lambda emit: SimpleNamespace(context=dict, close=lambda: None))

    server = RealtimeServer(factory, require_token(auth), port=0).start()
    try:
        with open_connection(server.port, auth.path) as ws:
            def expect(kind, *, turn=None, text=None):
                event = json.loads(ws.recv(timeout=5))
                current = event.get("turn_id")
                if current in retired or event.get("text") == "stale":
                    report["stale_events"] += 1
                    raise ProtocolError("A cancelled turn delivered a late event")
                if kind != event.get("type") or event.get("dropped_before"):
                    raise ProtocolError(f"Missing or out-of-order {kind}")
                if turn is not None and current != turn:
                    raise ProtocolError(f"Wrong turn for {kind}")
                if text is not None and event.get("text") != text:
                    raise ProtocolError(f"Wrong text for {kind}")
                return current

            expect("session.ready")
            for index in range(rounds):
                marker = f"block-{index}"
                ws.send(json.dumps({"type": "text", "text": marker}))
                turn = expect("turn.started")
                if not turn:
                    raise ProtocolError("Missing turn identifier")
                expect("response.delta", turn=turn, text=marker)
                start = time.perf_counter_ns()
                ws.send('{"type":"stop"}')
                expect("turn.cancelled", turn=turn)
                expect("stopped")
                times.append((time.perf_counter_ns() - start) / 1e6)
                retired.add(turn)
                # Keep the model's late callback outside the measured interval.
                if attempts.get(timeout=5) != turn:
                    raise ProtocolError("Wrong model received cancellation")
                report["late_result_attempts"] += 1

            # A subsequent complete turn must work even after the last stale reply.
            ws.send('{"type":"text","text":"probe"}')
            turn = expect("turn.started")
            expect("response.done", turn=turn, text="fresh")
            expect("turn.done", turn=turn)
            ws.send('{"type":"ping"}')
            expect("pong")
    except ProtocolError as error:
        report["error"] = str(error)
    except Exception as error:
        report["error"] = type(error).__name__
    finally:
        report["drained"] = server.close()

    report["acknowledged"] = len(times)
    if times:
        report["stop_to_stopped_ms"] = {
            "p50": round(statistics.median(times), 3),
            "p95": round(sorted(times)[math.ceil(0.95 * len(times)) - 1], 3),
            "max": round(max(times), 3),
        }
    report["ok"] = "error" not in report and report["drained"] and len(times) == rounds
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=100)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    with tempfile.TemporaryDirectory(prefix="clavis-realtime-") as directory:
        auth = TokenAuth(Path(directory) / "api-token", enabled=True)
        auth.token()  # Fresh private token confined to the temporary directory.
        report = benchmark(args.rounds, auth)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
