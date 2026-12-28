"""Durable configuration storage for the Clavis Agent terminal adapter."""
from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path


DEFAULT_CONFIG = {
    "enabled": True,
    "name": "Clavis Agent",
    "provider": "OpenAI",
    "backend": "openai-compatible",
    "base_url": "https://api.openai.com/v1",
    "api_style": "chat",
    "api_key": "",
    "model": "gpt-4o-mini",
    "system_prompt": "你是 Clavis 桌面助手。回答简洁、直接，优先使用中文；需要操作桌面时说明具体步骤。",
    "temperature": 0.3,
    "max_tokens": 2048,
    "context": {
        "max_chars": 60000,
        "keep_recent": 8,
        "summary_chars": 1200,
    },
    "timeout": 120,
    "realtime": {
        "enabled": False,
        "port": 8766,
        "narrate_tools": False,
    },
    "computer_control": {
        "enabled": True,
        "allow_windows": True,
        "allow_launch": True,
        "allow_input": True,
        "allow_clipboard": True,
        "allow_audio": True,
        "allow_android": True,
        "adb_serial": "",
        "allow_shell": False,
        "allow_documents": True,
        "allow_web": True,
        "allow_config": True,
        "allow_translate": True,
        "allow_transfer": True,
        "working_dir": str(Path.home()),
        "timeout": 20,
    },
    "sandbox": {
        "mode": "auto",
        "backend": "bwrap",
        "allow_unsandboxed": False,
        "network": False,
        "timeout": 60,
        "workspace_roots": [],
        "mask": [],
    },
    "mcp": {
        "enabled": True,
        "servers": {
            "mobile-mcp": {
                "command": "npx",
                "args": ["-y", "@mobilenext/mobile-mcp@latest"],
                "env": {"MOBILEMCP_DISABLE_TELEMETRY": "1"},
                "enabled": False,
                "network": True,
                "writable": ["~/.npm", "~/.cache"],
            },
            "wps": {
                "command": "uvx",
                "args": ["--no-config", "--python", "3.11", "wps-mcp@latest"],
                "enabled": False,
                "writable": ["~/.cache/uv"],
            },
        },
    },
    "skills": {"extra_dirs": [], "disabled": []},
    "pet": {
        "enabled": True,
        "image": "whale",
        "custom_url": "",
        "size": 112,
        "sounds": False,
        "volume": 0.7,
    },
    "voice": {
        "enabled": True,
        "auto_speak": True,
        "continuous": False,
        "stt_engine": "auto",
        "tts_engine": "auto",
        "tts_voice": "zh-cn",
        "tts_voice_id": "stella",
        "tts_speed": 150,
        "source": "",
        "vad_threshold": 500,
        "vad_silence_ms": 450,
        "max_seconds": 20,
        "barge_in": True,
        "hud": True,
        "push_to_talk": "Alt+Space",
        "captions_source": "system",
        "captions_translate": "zh",
        "captions_max_seconds": 8,
        "wake_word_enabled": False,
        "wake_word": "你好",
    },
    "translation": {
        "enabled": True,
        "source_language": "auto",
        "target_language": "zh",
        "style": "natural",
        "overlay": True,
        "auto_speak": False,
        "keep_history": True,
    },
    "transfer": {
        "enabled": True,
        "backend": "adb",
        "adb": "adb",
        "remote_dir": "/sdcard/Download/",
        "receive_dir": str(Path.home() / "Downloads"),
        "max_bytes": 2 * 1024 ** 3,
        "timeout": 1800,
        "mishare_script": "",
        "mishare_args": ["--phone-ip", "{phone_ip}", "--port", "{port}", "--wait"],
        "phone_ip": "",
        "port": 7236,
    },
    "screen": {
        "overlay": True,
        "capture_keep": 24,
        "selection_actions": ["translate", "ocr", "copy", "share", "ask"],
    },
    "search": {"enabled": True, "max_results": 10, "answer": True},
    "clipboard": {"enabled": True, "max_chars": 6000},
    "actions": {"enabled": True},
    "guide": {"enabled": True, "auto_step": False},
    "monitor": {
        "enabled": True,
        "selection": True,
        "clipboard": True,
        "window": True,
        "sensitivity": 0.55,
        "voice_actions": True,
        "auto_highlight_docs": False,
    },
    "documents": {"mode": "auto", "ocr_purpose": "text_recognition"},
    "office": {
        "enabled": True,
        "image_edit": {
            "enabled": True,
            "base_url": "",
            "api_key": "",
            "model": "gpt-image-2.5-sunburst",
            "endpoint": "images/edits",
            "command": "",
            "timeout": 240,
        },
    },
    "aif": {
        "enabled": True,
        "device_name": "",
        "terminal": "auto",
        "max_steps": 12,
        "execution": {"mode": "plan"},
        "long_task": {
            "enabled": True,
            "max_steps": 32,
            "max_tool_calls": 128,
            "max_seconds": 300,
        },
        "planning": {
            "shadow": False,
            "max_nodes": 12,
            "samples": 3,
        },
        "legacy_fallback": False,
    },
    "deepseek": {
        "server_tools": ["deepseek_web_search", "deepseek_read_url"],
        "safety_check": "high",
        "thinking": "auto",
        "reasoning_effort": "high",
        "conversation_title": True,
        "latest_reminder": True,
        "location": "",
        "platform": "Web",
        "language": "中文",
    },
    "activity": {
        "enabled": True,
        "poll_seconds": 5,
        "retention_days": 30,
        "recommendations": True,
        "min_interval": 900,
    },
    "security": {
        # Loopback commands require the per-user token by default. Health
        # remains public for service managers. Set false only for migration.
        "require_token": True,
        "redaction": "standard",
        "egress": {
            "allow_private": False,
            "allowlist": [],
        },
    },
    "interaction": {
        "resume_on_start": False,
    },
    "operations": {
        "keep_days": 30,
    },
    "proactive": {
        "auto_actions": False,
    },
    "grounding": {
        "vision": False,
    },
    "companion": {
        "enabled": True,
        "cooldown": 1200,
        "open_cooldown": 90,
        "poll_seconds": 30,
    },
    "intent": {"reflection": True, "memory": True, "knowledge": True},
    "memory": {"embedding_base_url": "", "embedding_model": ""},
    "agents": {"extra_dirs": []},
    "vision": {
        "enabled": False,
        "provider": "OpenAI",
        "base_url": "",
        "api_key": "",
        "model": "",
        "api_style": "chat",
        "timeout": 120,
    },
    "fallback": {
        "enabled": False,
        "base_url": "",
        "api_key": "",
        "model": "",
        "api_style": "chat",
        "timeout": 120,
    },
}


def deep_merge(base: Mapping, patch: Mapping) -> dict:
    """Recursively merge mappings without sharing mutable values with callers."""
    result = copy.deepcopy(dict(base))
    for key, value in patch.items():
        if isinstance(value, Mapping) and isinstance(result.get(key), Mapping):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def migrate_config(config: Mapping) -> tuple[dict, bool]:
    """Apply idempotent migrations and return an isolated configuration."""
    migrated = copy.deepcopy(dict(config))
    provider = str(migrated.get("provider") or "").lower()
    base_url = str(migrated.get("base_url") or "").lower()
    model = str(migrated.get("model") or "").strip()
    retired_models = {
        "deepseek-chat",
        "deepseek-reasoner",
        "deepseek-v4-flash",
        "deepseek-v4-flash-vision-exp",
    }
    changed = False
    if ("deepseek" in provider or "deepseek" in base_url) and model in retired_models:
        migrated["model"] = "deepseek-flash"
        changed = True
    return migrated, changed


class ConfigStore:
    """Thread-safe JSON repository with atomic, private writes."""

    def __init__(self, path: str | Path, defaults: Mapping | None = None):
        self.path = Path(path).expanduser()
        self.defaults = copy.deepcopy(dict(DEFAULT_CONFIG if defaults is None else defaults))
        self._lock = threading.RLock()

    def load(self) -> dict:
        with self._lock:
            exists = self.path.exists()
            try:
                value = json.loads(self.path.read_text(encoding="utf-8"))
                data = value if isinstance(value, dict) else {}
            except (OSError, ValueError):
                data = {}
            merged = deep_merge(self.defaults, data)
            if not exists:
                self._write(merged)
            return merged

    def replace(self, config: Mapping) -> dict:
        with self._lock:
            value = copy.deepcopy(dict(config))
            self._write(value)
            return copy.deepcopy(value)

    def patch(self, patch: Mapping) -> dict:
        with self._lock:
            value = deep_merge(self.load(), patch)
            self._write(value)
            return copy.deepcopy(value)

    def migrate(self) -> tuple[dict, bool]:
        with self._lock:
            value, changed = migrate_config(self.load())
            if changed:
                self._write(value)
            return value, changed

    def _write(self, config: Mapping) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(
            dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp"
        )
        temporary_path = Path(temporary)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(config, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary_path, 0o600)
            os.replace(temporary_path, self.path)
        finally:
            temporary_path.unlink(missing_ok=True)
