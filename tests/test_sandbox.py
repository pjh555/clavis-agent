from __future__ import annotations

import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

from aif.sandbox import (
    BwrapSandbox, SandboxManager, SandboxSpec, SandboxUnavailable,
)


class FakeBackend:
    name = "fake"

    def __init__(self, available: bool = False):
        self._available = available

    def available(self) -> bool:
        return self._available


def manager_for(root: Path, *, network: bool = False,
                mode: str = "auto", allow_unsandboxed: bool = False,
                backend=None) -> SandboxManager:
    config = {
        "sandbox": {
            "mode": mode,
            "network": network,
            "allow_unsandboxed": allow_unsandboxed,
        },
        "computer_control": {"working_dir": str(root), "timeout": 10},
    }
    return SandboxManager(config_provider=lambda: config, backend=backend)


def bwrap_available() -> bool:
    return BwrapSandbox().available()


@unittest.skipUnless(bwrap_available(), "bubblewrap is not installed")
class BwrapExecutionTests(unittest.TestCase):
    def test_shell_runs_and_can_write_workspace(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            result = manager_for(root).run_shell(
                "pwd; echo ok > inside.txt", {}, cwd=str(root), timeout=10)
            self.assertTrue(result.ok, result.error)
            self.assertEqual(result.sandbox, "bwrap")
            self.assertIn(str(root), result.stdout)
            self.assertEqual((root / "inside.txt").read_text().strip(), "ok")

    def test_shell_cannot_write_outside_workspace(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            outside = Path.home() / ("clavis-sandbox-escape-" + str(os.getpid()))
            if outside.exists():
                outside.unlink()
            result = manager_for(root).run_shell(
                f"echo bad > {outside}", {}, cwd=str(root), timeout=10)
            self.assertFalse(result.ok)
            self.assertFalse(outside.exists())
            self.assertIn("Directory nonexistent", result.error)

    def test_secret_environment_is_not_inherited(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old = os.environ.get("CLAVIS_SANDBOX_SECRET")
            os.environ["CLAVIS_SANDBOX_SECRET"] = "must-not-leak"
            try:
                result = manager_for(root).run_shell(
                    'printf "%s" "$CLAVIS_SANDBOX_SECRET"', {},
                    cwd=str(root), timeout=10)
            finally:
                if old is None:
                    os.environ.pop("CLAVIS_SANDBOX_SECRET", None)
                else:
                    os.environ["CLAVIS_SANDBOX_SECRET"] = old
            self.assertTrue(result.ok, result.error)
            self.assertEqual(result.stdout, "")

    def test_network_is_blocked_and_shared_only_when_requested(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]

        def accept_once():
            try:
                connection, _ = server.accept()
                connection.close()
            except OSError:
                pass
            finally:
                server.close()

        threading.Thread(target=accept_once, daemon=True).start()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            command = (
                "python3 -c 'import socket; "
                f"print(socket.socket().connect_ex((\"127.0.0.1\", {port})))'"
            )
            blocked = manager_for(root, network=False).run_shell(
                command, {}, cwd=str(root), timeout=10)
            self.assertTrue(blocked.ok, blocked.error)
            self.assertNotEqual(blocked.stdout.strip(), "0")
            allowed = manager_for(root, network=True).run_shell(
                command, {}, cwd=str(root), timeout=10)
            self.assertTrue(allowed.ok, allowed.error)
            self.assertEqual(allowed.stdout.strip(), "0")

    def test_timeout_kills_sandbox_process(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            started = time.time()
            result = manager_for(root).run_shell(
                "sleep 5", {}, cwd=str(root), timeout=0.5)
            self.assertTrue(result.timed_out)
            self.assertFalse(result.ok)
            self.assertLess(time.time() - started, 3)

    def test_mask_hides_a_directory_inside_workspace(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            secret = root / "secret"
            secret.mkdir()
            (secret / "creds").write_text("do-not-read")
            config = {
                "sandbox": {"mode": "auto"},
                "computer_control": {"working_dir": str(root), "timeout": 10},
            }
            manager = SandboxManager(config_provider=lambda: config)
            spec = SandboxSpec(
                cwd=str(root), read_write=(str(root),),
                mask=(str(secret),), timeout=10)
            backend = BwrapSandbox()
            result = backend.run(
                spec, ["/bin/sh", "-c", "cat secret/creds"], input_text=None)
            self.assertFalse(result.ok)
            self.assertNotIn("do-not-read", result.stdout)


class SandboxManagerPolicyTests(unittest.TestCase):
    def test_auto_without_backend_fails_closed(self):
        manager = manager_for(Path("/tmp"), backend=FakeBackend(False))
        with self.assertRaises(SandboxUnavailable):
            manager.run_shell("true", {}, cwd="/tmp", timeout=1)

    def test_auto_can_opt_in_to_host_fallback(self):
        manager = manager_for(Path("/tmp"), backend=FakeBackend(False),
                              allow_unsandboxed=True)
        result = manager.run_shell("printf host-ok", {}, cwd="/tmp", timeout=5)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.sandbox, "host")
        self.assertEqual(result.stdout, "host-ok")

    def test_strict_never_falls_back(self):
        manager = manager_for(Path("/tmp"), mode="strict",
                              backend=FakeBackend(False),
                              allow_unsandboxed=True)
        with self.assertRaises(SandboxUnavailable):
            manager.run_shell("true", {}, cwd="/tmp", timeout=1)

    def test_build_contains_isolation_flags(self):
        backend = BwrapSandbox("/bin/true")
        spec = SandboxSpec(cwd="/tmp", network=False, timeout=1)
        command = backend.build(spec, ["/bin/true"])
        self.assertIn("--unshare-all", command)
        self.assertIn("--clearenv", command)
        self.assertIn("--cap-drop", command)
        self.assertNotIn("--share-net", command)

    def test_build_adds_share_net_when_requested(self):
        backend = BwrapSandbox("/bin/true")
        command = backend.build(
            SandboxSpec(cwd="/tmp", network=True, timeout=1), ["/bin/true"])
        self.assertIn("--share-net", command)

    def test_status_reports_mode_and_backend(self):
        manager = manager_for(Path("/tmp"))
        status = manager.status()
        self.assertEqual(status["mode"], "auto")
        self.assertEqual(status["backend"], "bwrap")
        self.assertTrue(status["available"])
        self.assertFalse(status["network"])


@unittest.skipUnless(bwrap_available(), "bubblewrap is not installed")
class DaemonShellIntegrationTests(unittest.TestCase):
    def test_run_command_shell_uses_sandbox(self):
        import importlib.util

        daemon_path = Path(__file__).resolve().parents[1] / "clavis-agentd.py"
        loader = importlib.util.spec_from_file_location(
            "_sandbox_agentd", daemon_path)
        module = importlib.util.module_from_spec(loader)
        loader.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as temp:
            config = {
                "computer_control": {
                    "working_dir": temp, "timeout": 10, "allow_shell": True,
                },
                "sandbox": {"mode": "auto", "network": False},
            }
            result = module._run_command(
                "pwd; echo ok > inside.txt", config, shell=True)
            self.assertTrue(result["ok"], result)
            self.assertIn(temp, result["output"])
            self.assertEqual(
                (Path(temp) / "inside.txt").read_text().strip(), "ok")

            escape = Path.home() / ("clavis-daemon-escape-" + str(os.getpid()))
            if escape.exists():
                escape.unlink()
            failed = module._run_command(
                f"echo bad > {escape}", config, shell=True)
            self.assertFalse(failed["ok"])
            self.assertFalse(escape.exists())

            tool_result = module._execute_tool(
                "run_shell", {"command": "echo tool-ok > tool.txt"}, config)
            self.assertTrue(tool_result["ok"], tool_result)
            self.assertEqual(
                (Path(temp) / "tool.txt").read_text().strip(), "tool-ok")


if __name__ == "__main__":
    unittest.main()


class StreamProcessTests(unittest.TestCase):
    def test_stream_process_emits_lines_and_returns_output(self):
        lines = []
        result = SandboxManager._stream_process(
            ["/bin/sh", "-lc", "printf 'one\\ntwo\\n'"],
            cwd="/tmp", timeout=5, on_output=lines.append,
            sandbox="host", env=None)
        self.assertTrue(result.ok)
        self.assertEqual(lines, ["one", "two"])
        self.assertIn("one", result.output)
