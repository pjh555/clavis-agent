"""Conditional, looping control programs for GUI tasks.

The DAG planner is deliberately for tool tasks.  GUI control needs a different
shape: observe, choose a branch, act, verify, and repeat.  This module keeps
that loop explicit instead of hiding it in a fixed sequence of taps.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from .control import (ControlContext, ControlDirective, dialog_visible,
                      match_elements)

_START_WORDS = ("开始游戏", "开始", "进入游戏", "start", "play", "continue", "继续")
_CLOSE_WORDS = ("关闭", "取消", "跳过", "知道了", "稍后", "close", "cancel",
                "skip", "dismiss", "not now", "x", "×", "✕")
_DOWNLOAD_WORDS = ("下载", "更新资源", "资源下载", "download", "install")


@dataclass(frozen=True)
class ControlBranch:
    id: str
    outcome: str                 # execute | approval | clarify | done | scroll
    reason: str = ""
    directive: ControlDirective | None = None
    candidates: tuple[str, ...] = ()
    target: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "outcome": self.outcome,
                "reason": self.reason, "target": self.target,
                "candidates": list(self.candidates),
                **({"directive": self.directive.as_dict()}
                   if self.directive else {})}


def _lower(goal: str) -> str:
    return str(goal or "").casefold()


def _download_prompt(context: ControlContext) -> bool:
    blockers = tuple((context.app_state or {}).get("blockers") or ())
    text = (context.ocr_text + " " + " ".join(
        element.text for element in context.elements)).casefold()
    return "download" in blockers or (
        any(word in text for word in _DOWNLOAD_WORDS) and any(
            word in text for word in ("是否", "非wifi", "非 wifi", "确定", "确认")))


def _candidates(context: ControlContext, words: Iterable[str]):
    return match_elements(context, words)


def _tap(step_id: str, element, expected: str, confidence: float | None = None):
    text = (element.text or element.role or element.id).strip()[:40]
    return ControlDirective(
        step_id, f"点击「{text}」", "tap", text,
        {"x": element.center[0], "y": element.center[1]},
        {expected: True}, float(confidence if confidence is not None
                                else element.confidence),
        tuple(element.center))


@dataclass
class ControlProgram:
    goal: str
    kind: str                    # start | close | generic
    target_words: tuple[str, ...]
    close_words: tuple[str, ...]
    allow_scroll: bool = False

    def _target(self, context: ControlContext):
        return _candidates(context, self.target_words)

    def _blocker(self, context: ControlContext):
        return _candidates(context, self.close_words)

    @staticmethod
    def _ambiguous(candidates) -> bool:
        if len(candidates) < 2:
            return False
        first, second = candidates[0], candidates[1]
        if first.text.strip().casefold() != second.text.strip().casefold():
            return False
        return (abs(float(first.confidence) - float(second.confidence)) < 0.08
                and first.center != second.center)

    def decide(self, context: ControlContext,
               history: Iterable[ControlDirective] = ()) -> ControlBranch:
        target = self._target(context)
        blocker = self._blocker(context)
        executed = list(history)
        if self.kind != "close" and _download_prompt(context):
            return ControlBranch(
                "download", "approval",
                "当前弹窗涉及下载/更新资源，需要用户确认",
                target="下载/更新")
        if target:
            if self._ambiguous(target):
                return ControlBranch(
                    "ambiguous", "clarify", "目标存在多个同名候选，需要确认",
                    candidates=tuple(item.text for item in target[:6]),
                    target=target[0].text)
            expected = "dialog_closed" if self.kind == "close" else "screen_changed"
            return ControlBranch(
                "target", "execute", "目标可见",
                directive=_tap("close" if self.kind == "close" else "start",
                               target[0], expected), target=target[0].text)
        if blocker:
            if self.kind == "start" and executed:
                return ControlBranch(
                    "blocked_after_start", "approval",
                    "开始操作后出现阻断弹窗，需要用户处理下载/更新提示",
                    target=blocker[0].text)
            return ControlBranch(
                "blocker", "execute", "先关闭阻断弹窗",
                directive=_tap("clear_blocker", blocker[0], "dialog_closed"),
                target=blocker[0].text)
        if self.kind == "close" and not dialog_visible(
                context.ocr_text + " " + " ".join(
                    item.text for item in context.elements)):
            return ControlBranch("done", "done", "当前没有阻断弹窗")
        if self.kind == "start" and any(
                str(item.id) == "start" for item in executed) and not target:
            return ControlBranch("done", "done", "开始操作后界面已离开目标控件")
        if self.allow_scroll:
            return ControlBranch(
                "scroll", "scroll", "目标不在当前屏幕，尝试滚动查找",
                directive=ControlDirective(
                    "scroll", "向上滑动查找目标", "scroll", "",
                    {"direction": "up", "duration": 400},
                    {"screen_changed": True}, 0.55))
        visible = [item.text.strip() for item in context.elements
                   if (item.text or "").strip()][:8]
        return ControlBranch(
            "clarify", "clarify", "当前界面没有找到目标控件",
            candidates=tuple(visible), target="")


class ControlProgramBuilder:
    @staticmethod
    def build(goal: str, context: ControlContext) -> ControlProgram | None:
        lower = _lower(goal)
        if any(word in lower for word in _CLOSE_WORDS):
            return ControlProgram(str(goal), "close", _CLOSE_WORDS, _CLOSE_WORDS)
        if any(word in lower for word in _START_WORDS):
            return ControlProgram(str(goal), "start", _START_WORDS, _CLOSE_WORDS)
        target = str(context.user_goal or goal or "").strip()
        if 2 <= len(target) <= 40:
            return ControlProgram(str(goal), "generic", (target,), _CLOSE_WORDS)
        return None
