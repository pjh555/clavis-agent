from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.terminal.health_probe import probe_platform
from aif.terminal.retention import prune_state_dir, trim_logs


class RetentionTests(unittest.TestCase):
    def test_dry_run_reports_without_deleting(self):
        with tempfile.TemporaryDirectory() as temp:
            for index in range(6):
                (Path(temp) / f"android-{index}.png").write_bytes(b"x")
            report = prune_state_dir(temp, keep=2)
            self.assertEqual(report["scanned"], 6)
            self.assertEqual(report["candidates"], 4)
            self.assertEqual(report["removed"], 0)
            self.assertEqual(len(list(Path(temp).glob("android-*.png"))), 6)

    def test_apply_keeps_newest(self):
        with tempfile.TemporaryDirectory() as temp:
            for index in range(6):
                path = Path(temp) / f"android-{index}.png"
                path.write_bytes(b"x")
                path.touch()
            report = prune_state_dir(temp, keep=2, apply=True)
            self.assertEqual(report["removed"], 4)
            self.assertEqual(len(list(Path(temp).glob("android-*.png"))), 2)


class LogTrimTests(unittest.TestCase):
    def test_trim_keeps_tail(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "server.stderr.log"
            path.write_bytes(b"a" * 2000 + b"TAIL")
            report = trim_logs(temp, max_bytes=100)
            self.assertEqual(report["trimmed"], 1)
            self.assertEqual(report["freed_bytes"], 0)
            applied = trim_logs(temp, max_bytes=100, apply=True)
            self.assertEqual(applied["trimmed"], 1)
            self.assertLessEqual(path.stat().st_size, 100)
            self.assertTrue(path.read_bytes().endswith(b"TAIL"))

    def test_small_log_untouched(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "small.log"
            path.write_bytes(b"ok")
            report = trim_logs(temp, max_bytes=100, apply=True)
            self.assertEqual(report["trimmed"], 0)
            self.assertEqual(path.read_bytes(), b"ok")


class HealthProbeTests(unittest.TestCase):
    def test_probe_reports_wayland_and_binaries(self):
        result = probe_platform(
            env={"WAYLAND_DISPLAY": "wayland-0", "XDG_CURRENT_DESKTOP": "niri"},
            which=lambda name: "/usr/bin/" + name if name in ("niri", "wl-copy") else None)
        self.assertTrue(result["wayland"])
        self.assertTrue(result["binaries"]["niri"]["ok"])
        self.assertFalse(result["binaries"]["adb"]["ok"])
        self.assertEqual(result["status"], "degraded")

    def test_missing_wayland_is_degraded(self):
        result = probe_platform(env={}, which=lambda name: "/usr/bin/" + name)
        self.assertFalse(result["wayland"])
        self.assertEqual(result["status"], "degraded")


if __name__ == "__main__":
    unittest.main()
