from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from aif.surfaces.screen import ScreenRegion, parse_geometry
from aif.surfaces.translation import (
    TranslationService, detect_language, normalize_language,
)
from aif.surfaces.transfer import (
    TransferManager, parse_adb_devices, sanitize_name,
)


class FakeProvider:
    name = "fake"

    def __init__(self, text: str = "你好，世界"):
        self.text = text
        self.requests = []

    def complete(self, request):
        self.requests.append(request)
        return SimpleNamespace(text=self.text, model="fake-1",
                               usage={"total_tokens": 12})


class TranslationTests(unittest.TestCase):
    def setUp(self):
        self.provider = FakeProvider()
        self.config = {"translation": {"target_language": "zh", "style": "natural"}}
        self.service = TranslationService(
            provider_getter=lambda: self.provider,
            config_provider=lambda: self.config,
        )

    def test_language_normalization(self):
        self.assertEqual(normalize_language("English"), "en")
        self.assertEqual(normalize_language("简体中文"), "zh")
        self.assertEqual(normalize_language("zh_CN"), "zh")
        self.assertEqual(normalize_language("klingon", "auto"), "auto")
        self.assertEqual(detect_language("hello world"), "en")
        self.assertEqual(detect_language("你好世界"), "zh")

    def test_translation_prompt_and_cache(self):
        result = self.service.translate_text("Hello world", target="zh")
        self.assertTrue(result["ok"])
        self.assertEqual(result["text"], "你好，世界")
        self.assertEqual(result["target_language"], "zh")
        self.assertFalse(result["cached"])
        request = self.provider.requests[0]
        self.assertIn("简体中文", request.system)
        self.assertEqual(request.options["surface"], "translation")
        cached = self.service.translate_text("Hello world", target="zh")
        self.assertTrue(cached["cached"])
        self.assertEqual(len(self.provider.requests), 1)

    def test_identity_when_source_equals_target(self):
        result = self.service.translate_text("你好", target="zh", source="zh")
        self.assertEqual(result["engine"], "identity")
        self.assertEqual(self.provider.requests, [])

    def test_image_pipeline_joins_ocr_pages(self):
        page = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        page.write(b"png")
        page.close()
        service = TranslationService(
            provider_getter=lambda: self.provider,
            config_provider=lambda: self.config,
            ocr=lambda path, purpose: ("Hello world\n\nSecond line",
                                       [{"text": "Hello world"},
                                        {"text": "Second line"}]),
        )
        try:
            result = service.translate_image(page.name, target="zh")
        finally:
            Path(page.name).unlink(missing_ok=True)
        self.assertEqual(result["ocr_text"], "Hello world\n\nSecond line")
        self.assertEqual(result["source_language"], "en")
        self.assertEqual(result["target_language"], "zh")
        self.assertEqual(len(self.provider.requests), 1)

    def test_empty_text_rejected(self):
        with self.assertRaises(ValueError):
            self.service.translate_text("  ")

    def test_glossary_is_passed_to_prompt(self):
        self.service.translate_text("API", target="zh", glossary={"API": "接口"})
        self.assertIn("API => 接口", self.provider.requests[0].system)


class ScreenTests(unittest.TestCase):
    def test_geometry_roundtrip(self):
        self.assertEqual(parse_geometry("100x50+10+-5"),
                         {"width": 100, "height": 50, "x": 10, "y": -5})
        self.assertEqual(parse_geometry("100x50"),
                         {"width": 100, "height": 50, "x": 0, "y": 0})
        self.assertEqual(parse_geometry("bad"), {})
        region = ScreenRegion.from_geometry("20x30+1+2", screen="DP-1")
        self.assertEqual(region.geometry, "20x30+1+2")
        self.assertEqual(region.to_dict()["screen"], "DP-1")


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.commands = []
        self.config = {
            "transfer": {
                "enabled": True,
                "adb": "adb",
                "remote_dir": "/sdcard/Download/",
                "receive_dir": str(self.root / "Downloads"),
                "max_bytes": 1024,
                "timeout": 30,
            }
        }

    def tearDown(self):
        self.temp.cleanup()

    def runner(self, command, *, timeout=30, job_id=""):
        self.commands.append(command)
        if command[:2] == ["adb", "devices"]:
            return {"ok": True, "output": (
                "List of devices attached\n"
                "10.0.0.2:5555 device product:mi model:Mi_14 device:fuxi "
                "transport_id:3\n")}
        if "pull" in command:
            destination = Path(command[-1])
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(b"received")
        return {"ok": True, "output": "1 file pushed"}

    def manager(self, **overrides):
        config = json.loads(json.dumps(self.config))
        config["transfer"].update(overrides)
        return TransferManager(config_provider=lambda: config,
                               state_dir=self.root / "state",
                               runner=self.runner, synchronous=True)

    def test_parse_devices(self):
        devices = parse_adb_devices(
            "List of devices attached\nabc\tdevice product:p model:Mi_14 transport_id:2\n"
            "offline-1\toffline\n")
        self.assertEqual(len(devices), 2)
        self.assertTrue(devices[0]["available"])
        self.assertEqual(devices[0]["model"], "Mi 14")
        self.assertFalse(devices[1]["available"])

    def test_sanitize_name(self):
        self.assertEqual(sanitize_name("../../a:b?.txt"), "a_b_.txt")
        self.assertTrue(sanitize_name("").startswith("transfer-"))

    def test_device_discovery_reports_the_runner_failure(self):
        manager = self.manager(adb="device-bridge")
        calls = []

        def failed(command, **kwargs):
            calls.append(command)
            return {"ok": False, "error": "bridge unavailable"}

        manager.runner = failed
        result = manager.list_devices()
        self.assertEqual(calls, [["device-bridge", "devices", "-l"]])
        self.assertEqual(result["devices"], [])
        self.assertFalse(result["backends"]["adb"]["available"])
        self.assertEqual(result["backends"]["adb"]["error"], "bridge unavailable")

    def test_list_devices(self):
        result = self.manager().list_devices()
        self.assertTrue(result["ok"])
        self.assertEqual(result["devices"][0]["id"], "10.0.0.2:5555")
        self.assertEqual(result["backends"]["adb"]["devices"], 1)

    def test_send_job_uses_argv_and_sanitizes(self):
        source = self.root / "a:b.txt"
        source.write_text("hello")
        manager = self.manager()
        result = manager.send(str(source), device="10.0.0.2:5555")
        self.assertTrue(result["ok"])
        job = manager.wait(result["job"]["job_id"])
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["destination"], "/sdcard/Download/a_b.txt")
        self.assertIn("push", self.commands[-1])
        self.assertNotIn("shell", self.commands[-1])

    def test_shutdown_cancels_and_waits_for_active_transfers(self):
        started, release = threading.Event(), threading.Event()

        def runner(_command, **_kwargs):
            started.set()
            release.wait(4)
            return {"ok": True}

        manager = TransferManager(config_provider=lambda: self.config,
                                  state_dir=self.root / "state", runner=runner)
        source = self.root / "note.txt"
        source.write_text("hello")
        job_id = manager.send(str(source))["job"]["job_id"]
        try:
            self.assertTrue(started.wait(1))
            self.assertFalse(manager.close(timeout=0))
            self.assertFalse(manager.send(str(source))["ok"])
            self.assertEqual(manager.get(job_id)["status"], "cancelled")
        finally:
            release.set()
            self.assertTrue(manager.close())
        self.assertEqual(manager.get(job_id)["status"], "cancelled")

    def test_restarted_transfer_history_marks_running_job_interrupted(self):
        state = self.root / "state"
        state.mkdir()
        (state / "transfers.json").write_text(json.dumps({"jobs": [
            {"job_id": "old", "direction": "send", "status": "running"}]}))
        manager = self.manager()
        self.assertEqual(manager.get("old")["status"], "interrupted")
        self.assertEqual(manager.wait("old", timeout=0)["status"], "interrupted")
        self.assertEqual(self.commands, [])

    def test_send_rejects_large_file(self):
        source = self.root / "big.bin"
        source.write_bytes(b"x" * 2048)
        result = self.manager().send(str(source))
        self.assertFalse(result["ok"])
        self.assertIn("文件过大", result["error"])

    def test_send_restricts_remote_directory(self):
        source = self.root / "note.txt"
        source.write_text("hi")
        manager = self.manager()
        result = manager.send(str(source), remote_dir="/data/local/tmp/../")
        self.assertTrue(result["ok"])
        self.assertTrue(result["job"]["destination"].startswith("/sdcard/Download/"))

    def test_pull_writes_destination(self):
        manager = self.manager()
        result = manager.pull("/sdcard/Download/report.pdf")
        self.assertTrue(result["ok"])
        job = manager.wait(result["job"]["job_id"])
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["bytes"], 8)
        self.assertTrue(Path(job["destination"]).is_file())

    def test_receive_requires_script(self):
        result = self.manager().receive_mishare(phone_ip="10.0.0.2")
        self.assertFalse(result["ok"])
        self.assertIn("mishare_script", result["error"])

    def test_receive_uses_configured_argv(self):
        script = self.root / "receive.py"
        script.write_text("# test")
        manager = self.manager(mishare_script=str(script), phone_ip="10.0.0.2")
        result = manager.receive_mishare()
        self.assertTrue(result["ok"])
        self.assertEqual(manager.wait(result["job"]["job_id"])["status"], "succeeded")
        self.assertIn(str(script), self.commands[-1])
        self.assertIn("10.0.0.2", self.commands[-1])

    def test_history_persists(self):
        manager = self.manager()
        source = self.root / "note.txt"
        source.write_text("hi")
        manager.send(str(source))
        reloaded = TransferManager(config_provider=lambda: self.config,
                                   state_dir=self.root / "state",
                                   runner=self.runner, synchronous=True)
        self.assertEqual(len(reloaded.list_jobs()), 1)


if __name__ == "__main__":
    unittest.main()
