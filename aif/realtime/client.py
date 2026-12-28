"""Interactive terminal for the Clavis duplex service. Use /help for commands."""
from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
import threading
from pathlib import Path

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from .transport import DEFAULT_PORT, HOST, MAX_COMMAND, MAX_EVENT, PATH, command

HELP = """Enter text or JSON, or use:
/text MESSAGE    /stop    /ping    /quit
/audio.start     /audio.stop
/watch    /watch windows [--screen]
/watch qtquick SETTINGS_TARGET    /watch atspi pid:123
/watch atspi "Application Name" --screen    /unwatch"""


def parse_command(line: str) -> dict:
    """Parse interactive shortcuts, while supporting all JSON commands."""
    line = line.strip()
    if not line:
        raise ValueError("Empty command")
    if line.startswith("{"):
        return command(line)
    if not line.startswith("/"):
        return {"type": "text", "text": line}
    name, _, args = line[1:].partition(" ")
    args = args.strip()
    if name == "text" and args:
        return {"type": "text", "text": args}
    if name in {"stop", "ping", "audio.start", "audio.stop", "unwatch"} and not args:
        return {"type": name}
    if name == "watch":
        parts = shlex.split(args)
        screen = bool(parts and parts[-1] == "--screen")
        if screen:
            parts.pop()
        if not parts or parts == ["windows"]:
            return {"type": "watch", "backend": "windows", "target": "", "screen": screen}
        if len(parts) == 2 and parts[0] in {"qtquick", "atspi"} and parts[1]:
            return {"type": "watch", "backend": parts[0], "target": parts[1], "screen": screen}
    raise ValueError("Invalid command. Use /help for syntax.")


def open_connection(port: int = DEFAULT_PORT, token_file: Path | None = None):
    """Open a local connection. Never put the token in a URL or process arguments."""
    if token_file is None:
        state = os.environ.get("CLAVIS_AGENT_STATE", Path.home() / ".local/state/clavis-agent")
        token_file = Path(state) / "api-token"
    token = token_file.read_text(encoding="utf-8").strip()
    if not token or not token.isprintable() or not token.isascii():
        raise ValueError("Missing or invalid Clavis token")
    return connect(f"ws://{HOST}:{port}{PATH}", additional_headers={"X-Clavis-Token": token},
                   proxy=None, compression=None, open_timeout=4, close_timeout=1, max_size=MAX_EVENT)


def _input(ws) -> None:
    # Use an independent file object so a blocked readline does not hold
    # sys.stdin's lock when the server closes an interactive connection.
    try:
        with os.fdopen(os.dup(sys.stdin.fileno()), encoding="utf-8") as terminal:
            for raw in terminal:
                line = raw.strip()
                if not line:
                    continue
                if line == "/quit":
                    break
                if line == "/help":
                    print(HELP, file=sys.stderr)
                    continue
                try:
                    msg = json.dumps(parse_command(line), ensure_ascii=False, allow_nan=False)
                    if len(msg.encode()) > MAX_COMMAND:
                        raise ValueError("Command too large")
                except (ValueError, RecursionError) as error:
                    print(error, file=sys.stderr)
                    continue
                ws.send(msg)
    except (WebSocketException, OSError):
        pass
    finally:
        ws.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, epilog=HELP,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", default=DEFAULT_PORT, type=int)
    parser.add_argument("--token-file", type=Path)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("Invalid port")
    try:
        with open_connection(args.port, args.token_file) as ws:
            if sys.stdin.isatty():
                print(HELP, file=sys.stderr)
            threading.Thread(target=_input, args=(ws,), daemon=True).start()
            for event in ws:
                print(event, flush=True)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, WebSocketException) as error:
        print(f"Realtime connection failed ({type(error).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
