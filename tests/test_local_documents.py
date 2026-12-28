"""Local file handling, independent of daemon startup or any external provider."""
from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from aif.surfaces.files import classify, clean_ocr_text
from aif.terminal import documents


class LocalDocumentTests(unittest.TestCase):
    def test_ocr_metadata_and_file_classification(self):
        self.assertEqual(clean_ocr_text("表格 <|ref|>x\ny<|/ref|> 数值 [[1]]"), "表格 数值")
        self.assertEqual(classify("A.PDF"), "document")
        self.assertEqual(classify("A.md"), "code")
        self.assertEqual(classify("A.md", include_text=False), "file")
        self.assertEqual(classify("A.qml", include_text=False), "code")

    def test_slides_are_read_in_numeric_order_and_capped(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "test.pptx"
            with zipfile.ZipFile(path, "w") as book:
                for i in (10, 2, 1):
                    book.writestr(f"ppt/slides/slide{i}.xml", f"<a:p><a:t>Page {i}</a:t></a:p>")
            text = documents.extract_document_text(path, 100)
            self.assertEqual(text.splitlines(), [
                "[Slide 1] Page 1", "[Slide 2] Page 2", "[Slide 3] Page 10"])
            self.assertLessEqual(len(documents.extract_document_text(path, 14)), 14)
            self.assertIsNone(documents.extract_document_text(path, 0))

    def test_document_conversion_streams_input_and_reports_failure(self):
        with patch.object(documents, "PANDOC_BIN", Path(__file__)), \
                patch.object(documents.subprocess, "run") as run:
            run.return_value.returncode = 1
            run.return_value.stderr = "conversion failed"
            error = documents.pandoc_document("docx", Path("result.docx"), "标题", "正文", 10)
        self.assertIn("conversion failed", error)
        self.assertEqual(run.call_args.kwargs["input"], "# 标题\n\n正文")
        self.assertEqual(run.call_args.kwargs["timeout"], 10)
        self.assertIn("markdown", run.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
