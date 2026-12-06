"""Interaction surfaces built on top of the AIF capability layer.

A *surface* is a short-lived, screen-anchored interaction (a selection lens,
a translation card, a transfer sheet).  Surfaces reuse L2-L4 services but keep
their own state machine so the shell can render them without knowing which
model or device produced the result.
"""
from .accessibility import available as a11y_available, observe as a11y_observe
from .action_grammar import ActionIntent, parse_intent
from .action_loop import Step, run as run_action_loop
from .app_identity import IdentityProvider, resolve_identity
from .event_bridge import to_input_event
from .apps import AppIdentity, app_profile, clean_app_id, describe_app, resolve_app
from .plan_builder import build_plan
from .state_ledger import VerifiedStateLedger
from .captions import LiveCaptionService
from .actions import suggest as suggest_actions
from .annotate import DocumentAnnotator, parse_blocks
from .clipboard import ClipboardAnalyzer, detect_kind, is_secret
from .files import FileAnalysisService, classify as classify_file
from .guide import GuideService
from .intent import IntentSuggestionService
from .office import (CommandResult, ImageEditService, OfficeCollaborationService, build_image_html,
                     build_rich_text_html, build_table_html, is_office_window)
from .vision import ImageAnalysisService
from .text import TextAnalysisService
from .writing import WritingService
from .commands import DocumentCommandService
from .screen import ScreenCapture, ScreenRegion, parse_geometry
from .search import NaturalLanguageSearch, plan_query
from .translation import TranslationService, normalize_language
from .transfer import TransferManager, parse_adb_devices

__all__ = [
    "a11y_available",
    "a11y_observe",
    "ActionIntent",
    "parse_intent",
    "Step",
    "run_action_loop",
    "IdentityProvider",
    "resolve_identity",
    "to_input_event",
    "AppIdentity",
    "app_profile",
    "build_plan",
    "VerifiedStateLedger",
    "clean_app_id",
    "describe_app",
    "resolve_app",
    "FileAnalysisService",
    "GuideService",
    "IntentSuggestionService",
    "CommandResult",
    "ImageEditService",
    "OfficeCollaborationService",
    "build_image_html",
    "build_rich_text_html",
    "build_table_html",
    "is_office_window",
    "ImageAnalysisService",
    "TextAnalysisService",
    "WritingService",
    "DocumentCommandService",
    "classify_file",
    "suggest_actions",
    "DocumentAnnotator",
    "parse_blocks",
    "ClipboardAnalyzer",
    "detect_kind",
    "is_secret",
    "LiveCaptionService",
    "NaturalLanguageSearch",
    "plan_query",
    "ScreenCapture",
    "ScreenRegion",
    "parse_geometry",
    "TranslationService",
    "normalize_language",
    "TransferManager",
    "parse_adb_devices",
]
