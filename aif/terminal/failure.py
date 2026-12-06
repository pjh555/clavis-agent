"""Failure classification for task/job observability."""
from __future__ import annotations

import re

from ..errors import ErrorKind

_CLASSES: tuple[tuple[str, re.Pattern], ...] = (
    ("permission", re.compile(r"权限|未启用|denied|forbidden|permission", re.I)),
    ("confirmation", re.compile(r"确认|confirm|waiting_confirmation", re.I)),
    ("timeout", re.compile(r"超时|timeout|timed out", re.I)),
    ("provider", re.compile(r"模型|provider|api[_ ]?key|rate.?limit|502|上游", re.I)),
    ("network", re.compile(r"网络|network|connection|dns|offline", re.I)),
    ("validation", re.compile(r"缺少|无效|invalid|不能为空|参数", re.I)),
    ("tool", re.compile(r"工具|tool|设备|device|adb|niri", re.I)),
    ("grounding", re.compile(r"grounding|控件|定位|找不到元素|control", re.I)),
    ("uncertain", re.compile(r"结果未知|uncertain|reconcil", re.I)),
    ("cancelled", re.compile(r"取消|cancel", re.I)),
)


def classify_failure(error: str | None) -> str:
    text = str(error or "")
    if not text:
        return "none"
    for name, pattern in _CLASSES:
        if pattern.search(text):
            return name
    return "unknown"


_ERROR_KINDS = {
    "none": ErrorKind.NONE,
    "permission": ErrorKind.PERMISSION_DENIED,
    "confirmation": ErrorKind.NEEDS_APPROVAL,
    "timeout": ErrorKind.TIMEOUT,
    "provider": ErrorKind.PROVIDER_ERROR,
    "network": ErrorKind.NETWORK_ERROR,
    "validation": ErrorKind.VALIDATION_ERROR,
    "grounding": ErrorKind.GROUNDING_ERROR,
    "uncertain": ErrorKind.UNCERTAIN_OPERATION,
    "cancelled": ErrorKind.CANCELLED,
    "tool": ErrorKind.TOOL_ERROR,
    "unknown": ErrorKind.UNKNOWN,
}


def classify_error(error: str | None) -> ErrorKind:
    return _ERROR_KINDS.get(classify_failure(error), ErrorKind.UNKNOWN)
