from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from aif.surfaces.search import NaturalLanguageSearch, plan_query


class PlanTests(unittest.TestCase):
    def test_plan_extracts_type_time_and_folder(self):
        plan = plan_query("帮我找上周下载的 PDF 文件")
        self.assertIn("pdf", plan.extensions)
        self.assertEqual(plan.changed_within, "7d")
        self.assertTrue(any(item.endswith("Downloads") for item in plan.directories))

    def test_plan_images_and_desktop(self):
        plan = plan_query("昨天的截图")
        self.assertIn("png", plan.extensions)
        self.assertEqual(plan.changed_within, "2d")

    def test_plan_plain_term(self):
        plan = plan_query("quarterly report")
        self.assertIn("quarterly", plan.term)
        self.assertEqual(plan.extensions, [])


class FakeProvider:
    name = "fake"

    def __init__(self):
        self.requests = []

    def complete(self, request):
        self.requests.append(request)
        return SimpleNamespace(text="Found the answer.", model="fake-1")


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.commands = []

    def tearDown(self):
        self.temp.cleanup()

    def runner(self, command, timeout=8):
        self.commands.append(command)
        return {"ok": True, "output": f"{self.root / 'report.pdf'}\n"}

    def test_file_search_builds_safe_argv(self):
        (self.root / "report.pdf").write_bytes(b"%PDF")
        search = NaturalLanguageSearch(fd="fd", command_runner=self.runner,
                                       max_results=3)
        files = search.search_files("上周下载的 PDF")
        self.assertEqual(files[0]["name"], "report.pdf")
        command = self.commands[-1]
        self.assertNotIn("sh", command)
        self.assertIn("--changed-within", command)
        self.assertIn("pdf", command)

    def test_actions_and_model_answer(self):
        (self.root / "report.pdf").write_bytes(b"%PDF")
        provider = FakeProvider()
        search = NaturalLanguageSearch(fd="fd", command_runner=self.runner,
                                       provider_getter=lambda: provider)
        result = search.search("打开浏览器")
        self.assertTrue(result["ok"])
        self.assertEqual(result["actions"][0]["type"], "open_app")
        self.assertEqual(result["answer"], "Found the answer.")
        self.assertEqual(len(provider.requests), 1)

    def test_empty_query(self):
        search = NaturalLanguageSearch(fd="fd", command_runner=self.runner)
        self.assertFalse(search.search(" ")["ok"])

    def test_no_fd_returns_no_files(self):
        from unittest import mock
        with mock.patch("aif.surfaces.search.shutil.which", return_value=None):
            search = NaturalLanguageSearch(fd="", command_runner=self.runner,
                                           provider_getter=None)
            self.assertEqual(search.search_files("anything"), [])


if __name__ == "__main__":
    unittest.main()
