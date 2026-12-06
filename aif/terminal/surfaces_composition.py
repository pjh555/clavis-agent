"""Surface service factories used by the terminal composition root."""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from aif.surfaces.guide_memory import GuideMemory
from aif.surfaces import (
    ClipboardAnalyzer, CommandResult, DocumentAnnotator, DocumentCommandService,
    FileAnalysisService, GuideService, ImageAnalysisService, ImageEditService,
    IntentSuggestionService, LiveCaptionService, NaturalLanguageSearch,
    OfficeCollaborationService, ScreenCapture, TextAnalysisService,
    TranslationService, TransferManager, WritingService,
)


@dataclass(frozen=True)
class SurfaceServices:
    state_dir: Path
    load_config: Callable[[], dict]
    graphical_env: Callable[[], dict]
    surface_provider: Callable[[], Any]
    vision_provider: Callable[[], Any]
    deepseek_ocr: Callable[..., tuple[str, int]]
    extract_document_text: Callable[..., str | None]
    translation_service: Callable[[], Any]
    screen_capture: Callable[[], Any]
    crop_document_page: Callable[..., dict]
    focused_output_geometry: Callable[[dict], dict]
    caption_transcribe: Callable[..., dict]
    caption_translate: Callable[..., str]
    stop_voice: Callable[[], None]


def build_writing(services: SurfaceServices) -> WritingService:
    return WritingService(provider_getter=services.surface_provider)


def build_document_commands(services: SurfaceServices) -> DocumentCommandService:
    return DocumentCommandService(provider_getter=services.surface_provider)


def build_office(services: SurfaceServices) -> OfficeCollaborationService:
    def office_runner(args, *, input_data=None, timeout=20):
        argv = list(args)
        capture = not argv or argv[0] != "wl-copy"
        completed = subprocess.run(
            argv, input=input_data, timeout=timeout, check=False,
            capture_output=capture,
            stdout=None if capture else subprocess.DEVNULL,
            stderr=None if capture else subprocess.DEVNULL,
            env=services.graphical_env())
        return CommandResult(completed.returncode,
                             completed.stdout or b"", completed.stderr or b"")
    return OfficeCollaborationService(
        services.state_dir / "office", runner=office_runner)


def build_office_image_editor(services: SurfaceServices) -> ImageEditService:
    return ImageEditService(services.load_config, services.state_dir)


def build_screen_capture(services: SurfaceServices) -> ScreenCapture:
    config = services.load_config()
    screen_cfg = config.get("screen") if isinstance(config.get("screen"), dict) else {}
    return ScreenCapture(services.state_dir,
                         keep=int(screen_cfg.get("capture_keep") or 24))


def build_translation(services: SurfaceServices) -> TranslationService:
    def ocr(path: str, purpose: str = "text_recognition"):
        text, _pages = services.deepseek_ocr(
            services.load_config(), Path(path), purpose)
        return text, text

    return TranslationService(
        provider_getter=services.surface_provider,
        ocr=ocr,
        config_provider=services.load_config,
    )


def build_transfer(services: SurfaceServices) -> TransferManager:
    return TransferManager(config_provider=services.load_config,
                           state_dir=services.state_dir)


def build_file_analyzer(services: SurfaceServices) -> FileAnalysisService:
    def extract(path: str) -> str:
        return services.extract_document_text(Path(path), 200_000) or ""

    def ocr(path: str, purpose: str = "text_recognition"):
        return services.deepseek_ocr(services.load_config(), Path(path), purpose)

    def translate(text: str, target: str) -> str:
        result = services.translation_service().translate_text(text, target=target)
        return str(result.get("text") or "")

    return FileAnalysisService(
        extract_text=extract,
        ocr=ocr,
        provider_getter=services.surface_provider,
        translate=translate,
    )


def build_document_annotator(services: SurfaceServices) -> DocumentAnnotator:
    def capture(geometry: str) -> dict:
        return services.screen_capture().capture(geometry, label="annotate")

    def ocr(path: str, purpose: str = "rich_layout_recognition"):
        return services.deepseek_ocr(services.load_config(), Path(path), purpose)

    return DocumentAnnotator(
        capture=capture,
        output_geometry=lambda: services.focused_output_geometry(
            services.load_config()),
        ocr=ocr,
        provider_getter=services.surface_provider,
        prepare=services.crop_document_page,
    )


def build_image_analyzer(services: SurfaceServices) -> ImageAnalysisService:
    def ocr(path: str, purpose: str = "rich_layout_recognition"):
        return services.deepseek_ocr(services.load_config(), Path(path), purpose)

    return ImageAnalysisService(
        provider_getter=lambda: (services.vision_provider()
                                 or services.surface_provider()),
        ocr=ocr,
    )


def build_intent_suggester(services: SurfaceServices) -> IntentSuggestionService:
    config = services.load_config()
    monitor = config.get("monitor") if isinstance(config.get("monitor"), dict) else {}
    return IntentSuggestionService(
        target_language=str((config.get("translation") or {}).get("target_language") or "zh"),
        threshold=float(monitor.get("sensitivity") or 0.55),
    )


def build_text_analyzer(services: SurfaceServices) -> TextAnalysisService:
    def translate(text: str, target: str) -> str:
        result = services.translation_service().translate_text(text, target=target)
        return str(result.get("text") or "")

    return TextAnalysisService(
        provider_getter=services.surface_provider,
        translate=translate,
    )


def build_guide(services: SurfaceServices) -> GuideService:
    def capture(geometry: str, screen: str) -> dict:
        return services.screen_capture().capture(geometry, screen=screen, label="guide")

    def ocr(path: str, purpose: str = "text_recognition"):
        return services.deepseek_ocr(services.load_config(), Path(path), purpose)

    return GuideService(
        capture=capture,
        ocr=ocr,
        provider_getter=services.surface_provider,
        memory=GuideMemory(services.state_dir / "aif.sqlite3"),
    )


def build_clipboard_analyzer(services: SurfaceServices) -> ClipboardAnalyzer:
    config = services.load_config()
    cfg = config.get("clipboard") if isinstance(config.get("clipboard"), dict) else {}
    return ClipboardAnalyzer(
        provider_getter=services.surface_provider,
        config_provider=services.load_config,
        max_chars=int(cfg.get("max_chars") or 6000),
    )


def build_nl_search(services: SurfaceServices) -> NaturalLanguageSearch:
    config = services.load_config()
    cfg = config.get("search") if isinstance(config.get("search"), dict) else {}
    return NaturalLanguageSearch(
        provider_getter=(services.surface_provider
                         if cfg.get("answer", True) is not False else None),
        config_provider=services.load_config,
        max_results=int(cfg.get("max_results") or 10),
    )


def build_captions(services: SurfaceServices) -> LiveCaptionService:
    return LiveCaptionService(
        transcribe=services.caption_transcribe,
        translate=services.caption_translate,
        stop_callback=services.stop_voice,
    )
