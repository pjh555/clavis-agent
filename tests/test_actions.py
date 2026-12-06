from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from aif.surfaces.actions import suggest
from aif.surfaces.files import FileAnalysisService, classify
from aif.surfaces.guide import GuideService
from aif.surfaces.vision import ImageAnalysisService
from aif.surfaces.text import TextAnalysisService


class FakeProvider:
    name = "fake"

    def __init__(self, text="Result"):
        self.text = text
        self.requests = []

    def complete(self, request):
        self.requests.append(request)
        return SimpleNamespace(text=self.text, model="fake-1")


class ActionTests(unittest.TestCase):
    def test_region_actions(self):
        result = suggest({"type": "region", "imagePath": "/tmp/a.png"})
        labels = [item["label"] for item in result["actions"]]
        self.assertIn("提取文字", labels)
        self.assertIn("翻译文字", labels)
        self.assertIn("发送图片", labels)

    def test_text_actions(self):
        result = suggest({"type": "text", "text": "hello"})
        ids = [item["id"] for item in result["actions"]]
        self.assertIn("translate", ids)
        self.assertIn("summarize", ids)
        self.assertIn("ask", ids)

    def test_game_app_does_not_offer_page_summary(self):
        result = suggest({"type": "app", "label": "王者荣耀",
                          "app": "com.tencent.tmgp.sgame"})
        ids = [item["id"] for item in result["actions"]]
        self.assertNotIn("summarize_app", ids)
        self.assertNotIn("read_app", ids)
        self.assertNotIn("summarize_screen", ids)
        self.assertIn("ask", ids)

    def test_app_context_returns_recognized_identity(self):
        result = suggest({"type": "app", "label": "王者荣耀",
                          "app": "com.tencent.tmgp.sgame"})
        identity = result["app_identity"]
        self.assertEqual(identity["name"], "王者荣耀")
        self.assertEqual(identity["category"], "gaming")
        self.assertTrue(identity["evidence"])

    def test_observed_functions_relabel_suggestions(self):
        result = suggest({"type": "app", "label": "王者荣耀",
                          "app": "com.tencent.tmgp.sgame",
                          "app_functions": ["开始对局", "查看战绩"]})
        labels = [item["label"] for item in result["actions"]]
        self.assertEqual(labels[:2], ["开始对局", "查看战绩"])

    def test_document_app_still_offers_summary(self):
        result = suggest({"type": "app", "label": "周报.docx", "app": "wps"})
        ids = [item["id"] for item in result["actions"]]
        self.assertIn("summarize_app", ids)

    def test_file_actions(self):
        result = suggest({"type": "files", "files": ["/tmp/a.docx", "/tmp/b.pptx"]})
        ids = [item["id"] for item in result["actions"]]
        self.assertIn("summarize", ids)
        self.assertIn("extract", ids)
        self.assertIn("send", ids)

    def test_file_classification(self):
        self.assertEqual(classify("a.docx"), "document")
        self.assertEqual(classify("a.png"), "image")
        self.assertEqual(classify("a.py"), "code")
        self.assertEqual(classify("a.bin"), "file")


class FileAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.provider = FakeProvider("Summary text")

    def tearDown(self):
        self.temp.cleanup()

    def service(self):
        return FileAnalysisService(
            extract_text=lambda path: "Extracted body",
            provider_getter=lambda: self.provider,
            translate=lambda text, target: "[" + target + "] " + text,
        )

    def test_summarize(self):
        path = self.root / "a.docx"
        path.write_bytes(b"x")
        result = self.service().analyze([str(path)], action="summarize")
        self.assertTrue(result["ok"])
        self.assertEqual(result["summary"], "Summary text")
        self.assertIn("Extracted body", result["text"])
        self.assertEqual(len(self.provider.requests), 1)

    def test_extract(self):
        path = self.root / "a.txt"
        path.write_text("hello")
        result = self.service().analyze([str(path)], action="extract")
        self.assertEqual(result["results"][0]["text"], "hello")
        self.assertEqual(result["summary"], "")

    def test_translate(self):
        path = self.root / "a.txt"
        path.write_text("hello")
        result = self.service().analyze([str(path)], action="translate", target_language="zh")
        self.assertEqual(result["results"][0]["translation"], "[zh] hello")

    def test_missing_file(self):
        result = self.service().analyze([str(self.root / "no.docx")])
        self.assertEqual(result["results"][0]["kind"], "missing")


class TextAnalysisTests(unittest.TestCase):
    def test_summarize(self):
        provider = FakeProvider("A short summary")
        service = TextAnalysisService(provider_getter=lambda: provider)
        result = service.analyze("long text", action="summarize")
        self.assertTrue(result["ok"])
        self.assertEqual(result["text"], "A short summary")

    def test_translate(self):
        service = TextAnalysisService(provider_getter=lambda: FakeProvider(),
                                      translate=lambda text, target: "译:" + text)
        result = service.analyze("hello", action="translate", target_language="zh")
        self.assertEqual(result["text"], "译:hello")

    def test_empty(self):
        self.assertFalse(TextAnalysisService(lambda: None).analyze(" ")["ok"])


class VisionTests(unittest.TestCase):
    def test_vision_provider(self):
        class VisionProvider:
            name = "vision-fake"

            def complete(self, request):
                return SimpleNamespace(text="A screenshot with text", model="v1")

            def capabilities(self):
                return SimpleNamespace(vision=True)

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "shot.png"
            path.write_bytes(b"\x89PNG\r\n\x1a\n")
            service = ImageAnalysisService(provider_getter=lambda: VisionProvider())
            result = service.analyze(str(path))
        self.assertTrue(result["ok"])
        self.assertTrue(result["vision"])
        self.assertEqual(result["text"], "A screenshot with text")

    def test_ocr_fallback_without_vision(self):
        class NoVision:
            name = "no-vision"

            def capabilities(self):
                return SimpleNamespace(vision=False)

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "shot.png"
            path.write_bytes(b"png")
            service = ImageAnalysisService(
                provider_getter=lambda: NoVision(),
                ocr=lambda p, purpose: ("visible text", 1))
            result = service.analyze(str(path))
        self.assertTrue(result["ok"])
        self.assertEqual(result["engine"], "ocr")


class GuideTests(unittest.TestCase):
    def test_step(self):
        provider = FakeProvider(json.dumps({
            "instruction": "Click Settings",
            "target": "Settings",
            "done": False,
            "risk": "low",
        }))
        service = GuideService(
            capture=lambda geometry, screen: {"ok": True, "path": "/tmp/shot.png"},
            ocr=lambda path, purpose: ("Settings\nWi-Fi", 1),
            provider_getter=lambda: provider,
        )
        result = service.step("open settings")
        self.assertTrue(result["ok"])
        self.assertEqual(result["instruction"], "Click Settings")
        self.assertEqual(result["target"], "Settings")
        self.assertFalse(result["done"])

    def test_missing_goal(self):
        service = GuideService(capture=lambda g, s: {}, ocr=lambda p, x: ("", 0),
                               provider_getter=lambda: None)
        self.assertFalse(service.step("")["ok"])


if __name__ == "__main__":
    unittest.main()
