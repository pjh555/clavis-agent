"""Closed action vocabulary: every advertised verb must have a real tool.

The shell used to say things like "开黑" (queue together with a friend) with
no tool behind them.  This module is the single source of truth: UI labels,
app profiles and voice prompts may only use verbs defined here, and each verb
names the capabilities that can actually fulfil it.
"""
from __future__ import annotations

from typing import Any

ACTIONS: dict[str, dict[str, Any]] = {
    "start_game": {"label": "开始一局", "tools": ("app_task",),
                   "goal": "打开游戏并进入一局游戏"},
    "match": {"label": "查看匹配", "tools": ("app_task",),
              "goal": "查看当前游戏的可玩模式和匹配入口"},
    "rank": {"label": "查看排位", "tools": ("app_task",),
             "goal": "查看排位赛入口和当前段位"},
    "record": {"label": "看战绩", "tools": ("app_task",),
               "goal": "查看最近对局战绩"},
    "guide": {"label": "查攻略", "tools": ("web_search", "open_url"),
              "goal": "搜索并打开该游戏的新手攻略"},
    "play_music": {"label": "播放音乐", "tools": ("app_task",),
                   "goal": "播放音乐"},
    "next_track": {"label": "切歌", "tools": ("app_task", "android_keyevent"),
                   "goal": "切换到下一首"},
    "lyrics": {"label": "看歌词", "tools": ("app_task",),
               "goal": "打开当前歌曲的歌词"},
    "play_video": {"label": "继续播放", "tools": ("app_task",),
                   "goal": "继续播放当前视频"},
    "comments": {"label": "看评论", "tools": ("app_task",),
                 "goal": "打开当前内容的评论"},
    "summarize": {"label": "总结", "tools": ("annotate_document", "read_focused_app_text"),
                  "goal": "总结当前文档或页面"},
    "highlight": {"label": "划重点", "tools": ("annotate_document",),
                  "goal": "标出当前文档的重点"},
    "edit": {"label": "编辑", "tools": ("app_task",),
             "goal": "继续编辑当前文档"},
    "run": {"label": "运行", "tools": ("app_task",),
            "goal": "运行当前项目或代码"},
    "search": {"label": "搜索", "tools": ("web_search", "open_url"),
               "goal": "搜索用户想找的内容并打开结果"},
    "screenshot": {"label": "截图", "tools": ("capture_screen",),
                   "goal": "截取当前屏幕"},
    "draft": {"label": "草拟回复", "tools": ("app_task",),
              "goal": "为当前聊天草拟一条回复"},
    "read": {"label": "读内容", "tools": ("read_focused_app_text",),
             "goal": "读取当前窗口可见文字"},
}


def labels(*names: str) -> tuple[str, ...]:
    """Resolve verb ids to executable labels; unknown names are dropped."""
    return tuple(ACTIONS[name]["label"] for name in names if name in ACTIONS)


def plan_for(name: str, **overrides: Any) -> dict | None:
    action = ACTIONS.get(name)
    if not action:
        return None
    payload = {"id": name, "label": action["label"], "tools": list(action["tools"]),
               "goal": action["goal"]}
    payload.update(overrides)
    return payload
