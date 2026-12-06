"""Command-level execution policy layered below capability permissions.

Boolean permission toggles are useful for UX but too coarse for shell and MCP:
``allow_shell=true`` should not mean every command is safe.  This module keeps
a small, configurable rule set for obviously destructive shell commands and
for per-tool MCP decisions.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping


@dataclass(frozen=True)
class ExecDecision:
    allowed: bool
    requires_confirmation: bool = False
    reason: str = ""
    rule: str = ""


_DEFAULT_DENY = (
    (r"(^|[;&|]\s*)rm\s+(-[^\s]+\s+)*/(\s|$)", "删除根目录"),
    (r"\bmkfs(\.[a-z0-9]+)?\b", "格式化文件系统"),
    (r"\bdd\b[^\n]*\bof\s*=\s*/dev/(sd|nvme|vd|hd)", "写入块设备"),
    (r"\b(shutdown|reboot|poweroff|halt)\b", "关闭/重启系统"),
    (r":\s*\(\s*\)\s*\{.*\}\s*;\s*:", "fork bomb"),
    (r"\b(curl|wget)\b[^\n|]*\|\s*(ba|z|da)?sh\b", "下载内容直接交给 shell"),
    (r">\s*/dev/(sd|nvme|vd|hd)[a-z]", "覆盖块设备"),
    (r"\bchmod\s+(-R\s+)?777\s+/\s*$", "开放根目录权限"),
)

_DEFAULT_ASK = (
    (r"^\s*sudo\b", "sudo 提权"),
    (r"\b(systemctl|service)\b", "系统服务变更"),
    (r"\b(mount|umount|iptables|nft|ufw)\b", "系统/网络配置"),
    (r"\bkill\s+-9\b", "强制结束进程"),
    (r"\bgit\s+(push|reset\s+--hard|clean\s+-fdx)\b", "不可逆版本库操作"),
)


class ExecPolicy:
    def __init__(self, config_provider: Callable[[], Mapping[str, Any]] | None = None):
        self.config_provider = config_provider or (lambda: {})

    def _config(self) -> Mapping[str, Any]:
        try:
            config = self.config_provider() or {}
        except Exception:
            return {}
        security = config.get("security") if isinstance(config, Mapping) else {}
        security = security if isinstance(security, Mapping) else {}
        value = security.get("exec_policy")
        return value if isinstance(value, Mapping) else {}

    def _rules(self, key: str, defaults: tuple[tuple[str, str], ...]
               ) -> tuple[tuple[str, str], ...]:
        custom = self._config().get(key)
        if not isinstance(custom, (list, tuple)):
            return defaults
        rules = []
        for item in custom:
            if isinstance(item, str) and item.strip():
                rules.append((item, "用户策略"))
            elif isinstance(item, Mapping) and item.get("pattern"):
                rules.append((str(item["pattern"]), str(item.get("reason") or "用户策略")))
        return tuple(rules) or defaults

    def evaluate(self, capability: str, arguments: Mapping[str, Any] | None = None
                 ) -> ExecDecision:
        arguments = arguments if isinstance(arguments, Mapping) else {}
        if capability == "run_shell":
            return self._shell(str(arguments.get("command") or ""))
        if str(capability).startswith("mcp__"):
            return self._mcp(str(capability))
        return ExecDecision(True)

    def _shell(self, command: str) -> ExecDecision:
        text = command.strip()
        if not text:
            return ExecDecision(False, reason="空命令")
        for pattern, reason in self._rules("deny", _DEFAULT_DENY):
            if re.search(pattern, text, re.I | re.S):
                return ExecDecision(False, reason=f"命令策略拒绝：{reason}",
                                    rule=pattern)
        allow_prefixes = self._config().get("allow_prefixes")
        if isinstance(allow_prefixes, (list, tuple)):
            for prefix in allow_prefixes:
                if prefix and text.startswith(str(prefix)):
                    return ExecDecision(True)
        for pattern, reason in self._rules("ask", _DEFAULT_ASK):
            if re.search(pattern, text, re.I | re.S):
                return ExecDecision(True, True,
                                    reason=f"命令需要确认：{reason}",
                                    rule=pattern)
        return ExecDecision(True)

    def _mcp(self, name: str) -> ExecDecision:
        tools = self._config().get("mcp_tools")
        tools = tools if isinstance(tools, Mapping) else {}
        decision = str(tools.get(name) or tools.get("*") or "").lower()
        if decision in ("deny", "block", "off"):
            return ExecDecision(False, reason=f"MCP 工具已被策略拒绝：{name}")
        if decision in ("ask", "confirm"):
            return ExecDecision(True, True, reason=f"MCP 工具需要确认：{name}")
        return ExecDecision(True)
