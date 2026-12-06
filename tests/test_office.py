import base64
import json
import tempfile
import unittest
from pathlib import Path

from aif.surfaces.office import (
    CommandResult, ImageEditService, OfficeCollaborationService,
    build_rich_text_html, build_table_html, is_editable_office_window, is_office_window,
)


class FakeOfficeRunner:
    def __init__(self, selection_kind="text"):
        self.selection_kind = selection_kind
        self.selection_copied = False
        self.calls = []
        self.clipboard_writes = []

    def __call__(self, args, *, input_data=None, timeout=20):
        args = list(args)
        self.calls.append(args)
        if args[:4] == ["niri", "msg", "--json", "windows"]:
            payload = [{"id": 42, "app_id": "wps", "title": "报告.docx",
                        "is_focused": True}]
            return CommandResult(stdout=json.dumps(payload).encode())
        if args[:2] == ["wl-paste", "--list-types"]:
            if self.selection_copied:
                mime = "image/png" if self.selection_kind == "image" else "text/plain"
                return CommandResult(stdout=(mime + "\n").encode())
            return CommandResult(stdout=b"text/plain\n")
        if args[:2] == ["wl-paste", "--type"]:
            mime = args[2]
            if self.selection_copied and self.selection_kind == "image" and mime == "image/png":
                return CommandResult(stdout=b"\x89PNG\r\n\x1a\nselection")
            if self.selection_copied:
                return CommandResult(stdout="选中文字".encode())
            return CommandResult(stdout=b"old clipboard")
        if args and args[0] == "wl-copy":
            self.clipboard_writes.append((args, input_data))
            return CommandResult()
        if args and args[0] == "wtype":
            if "c" in args:
                self.selection_copied = True
            return CommandResult()
        if args and args[0] == "xdotool":
            if any("ctrl+c" in str(item) for item in args):
                self.selection_copied = True
            return CommandResult()
        return CommandResult()


class OfficeFormattingTests(unittest.TestCase):
    def test_office_window_detection_is_specific(self):
        self.assertTrue(is_office_window("wps", "季度报告.docx"))
        self.assertTrue(is_office_window("wpsoffice", "WPS Office"))
        self.assertFalse(is_editable_office_window("wpsoffice", "WPS Office"))
        self.assertTrue(is_editable_office_window("wps", "季度报告.docx"))
        self.assertTrue(is_office_window("org.libreoffice.LibreOffice.writer", "报告"))
        self.assertFalse(is_office_window("firefox", "在线文档搜索"))
        self.assertFalse(is_office_window("firefox", "WPS Office 使用指南"))
        self.assertFalse(is_office_window("com.example.password-manager", "Passwords"))

    def test_rich_text_escapes_content_and_applies_style(self):
        rendered = build_rich_text_html(
            "研发 <计划> & 进度", {"heading": 2, "bold": True, "color": "#123456"}
        ).decode()
        self.assertIn("<h2", rendered)
        self.assertIn("font-weight:700", rendered)
        self.assertIn("color:#123456", rendered)
        self.assertIn("研发 &lt;计划&gt; &amp; 进度", rendered)

    def test_table_is_rectangular_and_escaped(self):
        rendered = build_table_html([["A", "B"], [1, "<unsafe>"]], header_rows=1).decode()
        self.assertEqual(rendered.count("<th "), 2)
        self.assertEqual(rendered.count("<td "), 2)
        self.assertIn("&lt;unsafe&gt;", rendered)

    def test_insert_uses_active_office_caret_and_restores_clipboard(self):
        runner = FakeOfficeRunner()
        with tempfile.TemporaryDirectory() as directory:
            service = OfficeCollaborationService(directory, runner=runner, sleep=lambda _: None)
            result = service.insert_text("正文", {"alignment": "center"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["target"]["window_id"], "42")
        writes = runner.clipboard_writes
        self.assertEqual(writes[0][0][-1], "text/html")
        self.assertIn(b"text-align:center", writes[0][1])
        self.assertEqual(writes[-1][0][-1], "text/plain")
        self.assertEqual(writes[-1][1], b"old clipboard")

    def test_selected_image_is_exported_for_ai_editing(self):
        runner = FakeOfficeRunner("image")
        with tempfile.TemporaryDirectory() as directory:
            service = OfficeCollaborationService(directory, runner=runner, sleep=lambda _: None)
            context = service.inspect_selection()
            path = Path(context["selection"]["path"])
            self.assertTrue(path.is_file())
            self.assertTrue(path.read_bytes().startswith(b"\x89PNG"))
        self.assertEqual(context["selection"]["kind"], "image")


class ImageEditTests(unittest.TestCase):
    def test_base64_api_result_is_written_to_private_state(self):
        png = b"\x89PNG\r\n\x1a\n" + b"edited"
        calls = []

        def multipart(url, fields, files, **kwargs):
            calls.append((url, fields, files, kwargs))
            return {"data": [{"b64_json": base64.b64encode(png).decode()}]}

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.png"
            source.write_bytes(b"\x89PNG\r\n\x1a\nsource")
            config = {"base_url": "https://api.example/v1", "api_key": "secret",
                      "office": {"image_edit": {"model": "image-edit"}}}
            editor = ImageEditService(lambda: config, directory, multipart=multipart)
            result = editor.edit(str(source), "remove the background")
            output = Path(result["path"])
            self.assertEqual(output.read_bytes(), png)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        self.assertEqual(calls[0][0], "https://api.example/v1/images/edits")
        self.assertEqual(calls[0][1]["model"], "image-edit")
        self.assertEqual(calls[0][1]["output_format"], "png")


if __name__ == "__main__":
    unittest.main()
