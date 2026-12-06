"""Best-effort compensation planning for completed GUI control steps.

This is not a database transaction.  It produces an explicit, inspectable set
of reverse actions and marks steps whose external effect cannot be undone.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

_IRREVERSIBLE = ("下载", "购买", "支付", "发送", "发布", "删除", "授权",
                 "download", "buy", "pay", "send", "publish", "delete")


@dataclass(frozen=True)
class Compensation:
    kind: str                 # back | delete_text | home | manual
    reason: str
    reversible: bool = True
    arguments: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "reason": self.reason,
                "reversible": self.reversible,
                "arguments": dict(self.arguments)}


def build_compensation(session: Any) -> list[Compensation]:
    steps = [step for step in getattr(session, "steps", [])
             if getattr(step, "status", "") == "done"]
    actions: list[Compensation] = []
    for step in reversed(steps):
        directive = dict(getattr(step, "directive", {}) or {})
        action = str(directive.get("action") or "")
        target = str(directive.get("target") or "")
        instruction = str(directive.get("instruction") or "")
        text = " ".join((target, instruction)).casefold()
        if any(word in text for word in _IRREVERSIBLE):
            actions.append(Compensation(
                "manual", f"无法自动撤销：{target or instruction}",
                reversible=False))
            continue
        if action == "type":
            value = str((directive.get("arguments") or {}).get("text") or "")
            actions.append(Compensation(
                "delete_text", "删除本次输入的文字",
                arguments={"count": max(1, len(value))}))
        elif action in ("tap", "scroll", "long_press", "drag"):
            actions.append(Compensation("back", f"返回：{target or instruction}"))
        elif action == "key":
            key = str((directive.get("arguments") or {}).get("key") or "")
            if key.casefold() in ("home", "keycode_home"):
                actions.append(Compensation("home", "回到桌面"))
            else:
                actions.append(Compensation("back", "返回上一页"))
    if not actions and steps:
        actions.append(Compensation("manual", "没有可自动撤销的动作",
                                    reversible=False))
    return actions
