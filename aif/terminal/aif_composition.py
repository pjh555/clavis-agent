"""Composition of the AIF runtime from terminal-owned ports."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..runtime import AIFRuntime


@dataclass(frozen=True)
class AifCompositionDependencies:
    config_provider: Callable[[], dict]
    state_dir: Path
    history_load: Callable[[str], list[dict]]
    history_save: Callable[[str, list[dict]], None]
    specs_provider: Callable[[dict, str], list[dict]]
    tool_executor: Callable[[str, dict, dict, str], dict]
    environment_provider: Callable[[], dict]
    approval_target: Callable[[str, dict], dict | None]
    plan_verifier: Any
    prepare_attachments: Callable[[Any], list[dict]]
    user_content_builder: Callable[[str, list[dict], str], Any]
    attachment_history_text: Callable[[str, list[dict]], str]
    collect_artifacts: Callable[[Any, set], list[dict]]
    reply_files: Callable[[str, list[dict]], list[dict]]
    register_attachments: Callable[[str, list[dict]], None]
    review_attachment_metadata: Callable[[Any], list[dict]]
    tts: Callable[[str, dict], Any]
    max_steps: int = 12


def build_aif_runtime(deps: AifCompositionDependencies) -> AIFRuntime:
    return AIFRuntime(
        config_provider=deps.config_provider,
        state_dir=deps.state_dir,
        history_load=deps.history_load,
        history_save=deps.history_save,
        specs_provider=deps.specs_provider,
        tool_executor=deps.tool_executor,
        environment_provider=deps.environment_provider,
        approval_target=deps.approval_target,
        plan_verifier=deps.plan_verifier,
        prepare_attachments=deps.prepare_attachments,
        user_content_builder=deps.user_content_builder,
        attachment_history_text=deps.attachment_history_text,
        collect_artifacts=deps.collect_artifacts,
        reply_files=deps.reply_files,
        register_attachments=deps.register_attachments,
        review_attachment_metadata=deps.review_attachment_metadata,
        tts=deps.tts,
        max_steps=deps.max_steps,
    )
