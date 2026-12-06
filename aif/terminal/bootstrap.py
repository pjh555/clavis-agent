"""Composition helpers for the daemon entrypoint.

The daemon owns the terminal-specific ports (config, tools, perception and
surface handlers) and its module globals are patched by tests.  The helpers
here only *assemble* objects from those ports: every callable is late-bound by
the daemon, so nothing is captured at import time.  This keeps the HTTP/daemon
composition root in the existing ``aif.terminal`` package instead of growing
the entrypoint script.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import surfaces_composition
from .aif_composition import AifCompositionDependencies, build_aif_runtime
from .execution_composition import build_execution_core
from .planning_composition import (
    PlanningSnapshotPorts, android_snapshot, build_plan_verifier,
    linux_snapshot,
)
from .runtime import AgentRuntime
from .surfaces_composition import SurfaceServices

# Names registered in the shared AgentRuntime.  Kept here so the daemon does
# not repeat two long registration loops.
CORE_SERVICES = (
    "activity", "knowledge", "ledger", "plugins", "mcp", "voice",
    "application", "interaction", "aif", "execution",
)

SURFACE_SERVICES = (
    "writing", "document_commands", "office", "office_image_editor",
    "screen_capture", "translation", "transfer", "captions", "nl_search",
    "clipboard_analyzer", "file_analyzer", "guide", "text_analyzer",
    "intent_suggester", "image_analyzer", "document_annotator",
)


@dataclass(frozen=True)
class AifPorts:
    """Terminal-owned inputs for :func:`build_aif_runtime_from`."""

    config_provider: Callable[[], dict]
    state_dir: Path
    history_load: Callable[[str], list[dict]]
    history_save: Callable[[str, list[dict]], None]
    specs_provider: Callable[[dict, str], list[dict]]
    tool_executor: Callable[[str, dict, dict, str], dict]
    environment_provider: Callable[[], dict]
    approval_target: Callable[[str, dict], dict | None]
    prepare_attachments: Callable[[Any], list[dict]]
    user_content_builder: Callable[[str, list[dict], str], Any]
    attachment_history_text: Callable[[str, list[dict]], str]
    collect_artifacts: Callable[[Any, set], list[dict]]
    reply_files: Callable[[str, list[dict]], list[dict]]
    register_attachments: Callable[[str, list[dict]], None]
    review_attachment_metadata: Callable[[Any], list[dict]]
    tts: Callable[[str, dict], Any]
    perception: Any
    max_steps: int = 12


def build_aif_runtime_from(ports: AifPorts) -> Any:
    """Assemble the planning verifier and the AIF runtime from ports."""
    plan_verifier = build_plan_verifier(PlanningSnapshotPorts(
        android=lambda: android_snapshot(ports.perception),
        linux=lambda: linux_snapshot(ports.perception),
    ))
    return build_aif_runtime(AifCompositionDependencies(
        config_provider=ports.config_provider,
        state_dir=ports.state_dir,
        history_load=ports.history_load,
        history_save=ports.history_save,
        specs_provider=ports.specs_provider,
        tool_executor=ports.tool_executor,
        environment_provider=ports.environment_provider,
        approval_target=ports.approval_target,
        plan_verifier=plan_verifier,
        prepare_attachments=ports.prepare_attachments,
        user_content_builder=ports.user_content_builder,
        attachment_history_text=ports.attachment_history_text,
        collect_artifacts=ports.collect_artifacts,
        reply_files=ports.reply_files,
        register_attachments=ports.register_attachments,
        review_attachment_metadata=ports.review_attachment_metadata,
        tts=ports.tts,
        max_steps=ports.max_steps,
    ))


def build_execution_core_from(*, runtime: Callable, application: Callable,
                              interaction: Callable,
                              record_chat: Callable[[str], Any]) -> Any:
    return build_execution_core(
        runtime=runtime, application=application, interaction=interaction,
        record_chat=record_chat)


def surface_factories(services: Callable[[], SurfaceServices]
                      ) -> dict[str, Callable[[], Any]]:
    """One zero-argument factory per surface service, resolved on each use."""
    return {
        f"surface.{name}": (
            lambda name=name: getattr(
                surfaces_composition, "build_" + name)(services()))
        for name in SURFACE_SERVICES
    }


def register_services(runtime: AgentRuntime,
                      core: Mapping[str, Callable[[], Any]],
                      surfaces: Mapping[str, Callable[[], Any]]) -> None:
    """Register every core/surface factory with the shared runtime."""
    for name, factory in core.items():
        runtime.register(name, factory)
    for name, factory in surfaces.items():
        runtime.register(name, factory)
