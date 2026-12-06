"""Application state inference from visible labels and activity.

This is intentionally evidence-based: a state is emitted only when the current
screen contains labels that support it.  It gives control programs a coarse
world model without pretending to know hidden app internals.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

_RULES: dict[str, tuple[tuple[str, re.Pattern], ...]] = {
    "gaming": (
        ("login", re.compile(r"登录|微信登录|QQ登录|游客|账号|实名", re.I)),
        ("update", re.compile(r"更新|下载|资源检查|资源校验|补丁", re.I)),
        ("lobby", re.compile(r"大厅|开始游戏|开始匹配|排位|匹配|房间|组队", re.I)),
        ("matching", re.compile(r"匹配中|预计|取消匹配|寻找对手|等待", re.I)),
        ("draft", re.compile(r"禁用|选择英雄|召唤师技能|分路|确认英雄", re.I)),
        ("match", re.compile(r"击杀|助攻|经济|小地图|技能|回城|团战", re.I)),
        ("settlement", re.compile(r"胜利|失败|结算|评分|再来一局|战绩", re.I)),
    ),
    "messaging": (
        ("conversation", re.compile(r"发送|输入消息|聊天记录|表情|语音", re.I)),
        ("list", re.compile(r"会话|联系人|通讯录|未读|群聊", re.I)),
    ),
    "docs": (
        ("editor", re.compile(r"保存|编辑|插入|格式|撤销|重做", re.I)),
        ("reader", re.compile(r"页码|目录|阅读|缩放|书签", re.I)),
    ),
    "music": (
        ("player", re.compile(r"播放|暂停|下一首|进度|音量|歌词", re.I)),
        ("library", re.compile(r"歌单|专辑|歌手|收藏|最近播放", re.I)),
    ),
    "video": (
        ("player", re.compile(r"播放|暂停|下一集|字幕|倍速|进度", re.I)),
        ("catalog", re.compile(r"剧集|电影|番剧|推荐|收藏", re.I)),
    ),
}
_BLOCKERS = {
    "download": re.compile(r"下载|更新资源|安装资源|补丁", re.I),
    "update": re.compile(r"版本更新|更新公告|维护", re.I),
    "permission": re.compile(r"权限|授权|允许|禁止", re.I),
    "login": re.compile(r"登录|实名|账号", re.I),
    "announcement": re.compile(r"公告|活动|礼包", re.I),
}


@dataclass(frozen=True)
class AppState:
    app: str
    category: str
    state: str
    confidence: float
    evidence: tuple[str, ...] = ()
    blockers: tuple[str, ...] = ()
    actions: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {"app": self.app, "category": self.category,
                "state": self.state, "confidence": round(self.confidence, 3),
                "evidence": list(self.evidence),
                "blockers": list(self.blockers),
                "actions": list(self.actions)}


def detect_app_state(*, app: str, activity: str, text: str,
                     elements: Iterable[Any] = (), category: str = "") -> AppState:
    labels = " ".join(str(getattr(item, "text", "") or "") for item in elements)
    haystack = f"{text} {labels} {activity}".strip()
    lower = haystack.casefold()
    if not category:
        category = _category_from_text(lower)
    best_state, best_hits = "unknown", []
    for state, pattern in _RULES.get(category, ()):
        hits = [match.group(0) for match in pattern.finditer(haystack)]
        if len(hits) > len(best_hits):
            best_state, best_hits = state, hits
    blockers = tuple(name for name, pattern in _BLOCKERS.items()
                     if pattern.search(haystack))
    actions = _actions_for(category, best_state, blockers)
    confidence = min(0.95, 0.35 + 0.12 * len(best_hits)) if best_hits else 0.2
    return AppState(str(app), category, best_state, confidence,
                    tuple(dict.fromkeys(best_hits[:6])), blockers, actions)


def _category_from_text(text: str) -> str:
    if re.search(r"游戏|对局|英雄|皮肤|战绩|排位", text):
        return "gaming"
    if re.search(r"消息|聊天|联系人|群聊", text):
        return "messaging"
    if re.search(r"文档|表格|演示|pdf|word|excel", text):
        return "docs"
    if re.search(r"播放|歌单|专辑|音乐", text):
        return "music"
    if re.search(r"视频|剧集|电影|番剧", text):
        return "video"
    return "other"


def _actions_for(category: str, state: str, blockers: tuple[str, ...]) -> tuple[str, ...]:
    if blockers:
        return ("dismiss_blocker", "inspect")
    if category == "gaming":
        return {
            "lobby": ("start_match", "select_mode", "open_store"),
            "matching": ("cancel_match", "wait"),
            "draft": ("select_hero", "confirm"),
            "match": ("observe", "use_skill"),
            "settlement": ("continue", "view_stats"),
            "update": ("approve_download", "cancel"),
            "login": ("login",),
        }.get(state, ("observe",))
    if category == "messaging":
        return ("read", "reply", "send") if state == "conversation" else ("open_chat",)
    if category == "docs":
        return ("read", "edit", "save") if state == "editor" else ("read", "search")
    if category == "music":
        return ("play", "pause", "next", "previous") if state == "player" else ("select",)
    if category == "video":
        return ("play", "pause", "seek") if state == "player" else ("select",)
    return ("observe", "click", "type")
