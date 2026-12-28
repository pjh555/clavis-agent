"""Quickshell IPC transport. Only a locally configured bridge can receive calls."""
from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable

from ..action_context import action_cancelled
from .protocol import VERSION, failure


class QtQuickBackend:
    def __init__(self, *, path: str | None = None, run: Callable = subprocess.run,
                 environment: Callable[[], dict] = os.environ.copy):
        self._path = path if path is not None else os.environ.get("CLAVIS_QS_PATH", "")
        self._run = run
        self._environment = environment

    def _request(self, op: str, **args) -> dict:
        command = ["qs", "ipc"]
        if self._path:
            command += ["-p", self._path]
        payload = json.dumps(dict(version=VERSION, op=op, **args),
                             ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        command += ["call", "clavisAgent", "request", payload]
        try:
            env = self._environment()
            if op == "perform" and action_cancelled():
                return failure("cancelled", "Action cancelled before dispatch.")
            proc = self._run(command, env=env, timeout=5,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, check=False)
        except subprocess.TimeoutExpired:
            return failure("timeout", "Quickshell did not reply. Reinspect before acting.")
        except OSError:
            return failure("unavailable", "Cannot run qs. Check the Quickshell installation.")
        if proc.returncode:
            return failure("transport_failed" if op == "perform" else "unavailable",
                           "Check CLAVIS_QS_PATH and the running clavisAgent bridge.")
        try:
            if len(proc.stdout) > 8 * 1024 * 1024:
                raise ValueError
            result = json.loads(proc.stdout)
            if isinstance(result, str):  # CLI versions that quote the returned string
                result = json.loads(result)
            if (not isinstance(result, dict) or result.get("version") != VERSION
                    or type(result.get("ok")) is not bool):
                raise ValueError
            if not result["ok"]:
                return failure(str(result.get("code", "action_failed")),
                               str(result.get("error", "Bridge refused the request"))[:256])
            for field in ("target", "node_id", "action"):
                if field in args and result.get(field) != args[field]:
                    raise ValueError
            return result
        except (ValueError, RecursionError):
            return failure("invalid_response", "Invalid or mismatched Quickshell reply")

    def capture(self, *, target: str, max_nodes: int = 300) -> dict:
        return self._request("capture", target=target, max_nodes=max_nodes)

    def watch(self, *, target: str, max_nodes: int = 300) -> dict:
        # Old bridges only support capture, which would replace a pending action.
        result = self._request("watch", target=target, max_nodes=max_nodes)
        if result.get("code") == "invalid_request":
            return failure("bridge_upgrade_required", "Update AgentTree.qml to enable watch.")
        return result

    def perform(self, *, target: str, max_nodes: int, revision: str,
                node_id: str, action: str, value: object = None) -> dict:
        return self._request("perform", target=target, max_nodes=max_nodes,
                             revision=revision, node_id=node_id, action=action, value=value)
