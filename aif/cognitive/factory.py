"""Provider construction shared by the cognitive engine and the daemon.

Both the AIF runtime and the daemon-level voice / document helpers need a
provider that speaks the configured protocol.  Keeping the construction here
means the DeepSeek application APIs (OCR, ASR, TTS, Files) are wired exactly
once.
"""
from __future__ import annotations

from typing import Any, Mapping

from .base import ModelProvider
from .deepseek import DeepSeekProvider
from .openai_compat import OpenAICompatibleProvider

DEEPSEEK_DEFAULT_BASE_URL = "https://api.deepseek.com"
DEEPSEEK_DEFAULT_MODEL = "deepseek-flash"


def provider_kind(config: Mapping[str, Any]) -> str:
    """"deepseek" when the configured provider or base URL points at DeepSeek."""
    provider_name = str(config.get("provider") or "").lower()
    base_url = str(config.get("base_url") or "").lower()
    if "deepseek" in provider_name or "deepseek" in base_url:
        return "deepseek"
    return "openai"


def deepseek_extensions(config: Mapping[str, Any]) -> dict[str, Any]:
    """DeepSeek-specific extensions read from the `deepseek` config block."""
    raw = config.get("deepseek")
    deepseek_cfg = raw if isinstance(raw, Mapping) else {}
    server_tools = deepseek_cfg.get("server_tools",
                                    ["deepseek_web_search", "deepseek_read_url"])
    if isinstance(server_tools, Mapping):
        server_tools = [key for key, value in server_tools.items() if value]
    return {
        "server_tools": list(server_tools or []),
        "safety_check": deepseek_cfg.get("safety_check"),
        "thinking": deepseek_cfg.get("thinking", "auto"),
        "reasoning_effort": deepseek_cfg.get("reasoning_effort", "high"),
        "title": bool(deepseek_cfg.get("conversation_title", True)),
        "latest_reminder": bool(deepseek_cfg.get("latest_reminder", True)),
        "location": deepseek_cfg.get("location", ""),
        "platform": deepseek_cfg.get("platform", "Web"),
        "language": deepseek_cfg.get("language", "中文"),
    }


def build_provider(config: Mapping[str, Any], **overrides: Any) -> ModelProvider:
    """Build the provider described by `config`.

    Keyword overrides (`base_url`, `api_key`, `model`, `api_style`, `timeout`)
    replace the matching config value; this is how the fallback profile is
    built from the primary one.
    """
    kind = provider_kind(config)
    base_url = str(overrides.pop("base_url", None) or config.get("base_url") or "")
    api_key = str(overrides.pop("api_key", None) or config.get("api_key") or "")
    model = str(overrides.pop("model", None) or config.get("model") or "")
    style = str(overrides.pop("api_style", None) or config.get("api_style") or "chat").lower()
    timeout = int(overrides.pop("timeout", None) or config.get("timeout") or 120)
    if style == "auto":
        style = "chat"
    if kind == "deepseek":
        if not base_url:
            base_url = DEEPSEEK_DEFAULT_BASE_URL
        if not model:
            model = DEEPSEEK_DEFAULT_MODEL
        return DeepSeekProvider(base_url=base_url, api_key=api_key, model=model,
                                 style=style, timeout=timeout,
                                 extensions=deepseek_extensions(config))
    return OpenAICompatibleProvider(base_url=base_url, api_key=api_key, model=model,
                                    style=style, timeout=timeout,
                                    extensions=deepseek_extensions(config))
