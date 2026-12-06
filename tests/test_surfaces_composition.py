from __future__ import annotations

import tempfile
import unittest
from dataclasses import fields
from pathlib import Path

from aif.terminal import surfaces_composition as sc
from aif.terminal.surfaces_composition import SurfaceServices


def services(**overrides) -> SurfaceServices:
    values = {}
    for item in fields(SurfaceServices):
        name = item.name
        if name == "state_dir":
            values[name] = Path(tempfile.gettempdir())
        elif name == "load_config":
            values[name] = lambda: {"screen": {}, "clipboard": {}, "search": {},
                                    "monitor": {}, "translation": {}}
        elif name == "graphical_env":
            values[name] = lambda: {}
        elif name in ("deepseek_ocr",):
            values[name] = lambda *args, **kwargs: ("text", 1)
        elif name == "extract_document_text":
            values[name] = lambda *args, **kwargs: "text"
        elif name in ("crop_document_page", "focused_output_geometry"):
            values[name] = lambda *args, **kwargs: {}
        elif name in ("caption_transcribe", "caption_translate"):
            values[name] = lambda *args, **kwargs: {}
        else:
            values[name] = lambda *args, **kwargs: None
    values.update(overrides)
    return SurfaceServices(**values)


class SurfaceCompositionTests(unittest.TestCase):
    def test_lightweight_services_build(self):
        svc = services()
        self.assertEqual(type(sc.build_writing(svc)).__name__, "WritingService")
        self.assertEqual(type(sc.build_text_analyzer(svc)).__name__,
                         "TextAnalysisService")
        self.assertEqual(type(sc.build_intent_suggester(svc)).__name__,
                         "IntentSuggestionService")
        self.assertEqual(type(sc.build_clipboard_analyzer(svc)).__name__,
                         "ClipboardAnalyzer")
        self.assertEqual(type(sc.build_nl_search(svc)).__name__,
                         "NaturalLanguageSearch")

    def test_screen_and_caption_services_build(self):
        svc = services()
        self.assertEqual(type(sc.build_screen_capture(svc)).__name__,
                         "ScreenCapture")
        self.assertEqual(type(sc.build_captions(svc)).__name__,
                         "LiveCaptionService")


if __name__ == "__main__":
    unittest.main()
