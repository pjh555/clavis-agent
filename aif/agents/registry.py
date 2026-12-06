"""Built-in per-app agents and lookup by resolved identity."""
from __future__ import annotations

import threading

from .base import AgentSuggestion, AppAgent
from .runner import AppAgentRunner

_AGENTS: tuple[AppAgent, ...] = (
    AppAgent("gaming", "gaming", ("开始一局", "看战绩", "查攻略"),
             "轻快、直接、不打断操作", ("app_task", "web_search", "open_url"), "game_coach"),
    AppAgent("music", "music", ("播放音乐", "切歌", "看歌词"),
             "温和、边听边聊", ("app_task", "android_keyevent"), "music_partner"),
    AppAgent("video", "video", ("继续播放", "看评论", "搜索"),
             "安静陪看、不剧透", ("app_task", "web_search"), "watch_partner"),
    AppAgent("docs", "docs", ("总结", "划重点", "编辑"),
             "先给结论、再动手", ("annotate_document", "read_focused_app_text"), "doc_reviewer"),
    AppAgent("coding", "coding", ("运行", "编辑", "读内容"),
             "简洁、少打扰", ("app_task", "read_focused_app_text"), "coding_partner"),
    AppAgent("messaging", "messaging", ("草拟回复", "读内容"),
             "克制、不朗读隐私", ("app_task",), "draft_only"),
    AppAgent("browsing", "browsing", ("搜索", "读内容", "总结"),
             "简洁、给结论", ("web_search", "read_url", "open_url"), "research_partner"),
    AppAgent("generic", "other", ("我来处理",),
             "中性", ("app_task",), "generic"),
)

_BY_CATEGORY = {agent.category: agent for agent in _AGENTS}
_BY_KEY = {agent.key: agent for agent in _AGENTS}
_EXTERNAL: dict[str, AppAgent] = {}
_RUNNERS: dict[str, AppAgentRunner] = {}
_RUNNERS_LOCK = threading.RLock()


def all_agents() -> list[AppAgent]:
    """Built-ins plus hot-loaded plugins (dicts keep insertion order)."""
    merged = {agent.key: agent for agent in _AGENTS}
    merged.update(_EXTERNAL)
    return list(merged.values())


def set_external(agents: dict[str, AppAgent]) -> None:
    """Replace hot-loaded external agents atomically."""
    global _EXTERNAL
    _EXTERNAL = dict(agents)
    # A reloaded plugin must not keep its old runner's state.
    reset_runners()


def runner_for(identity) -> AppAgentRunner:
    """Return the stateful runner for the resolved app specialist."""
    agent = agent_for(identity)
    with _RUNNERS_LOCK:
        runner = _RUNNERS.get(agent.key)
        if runner is None or runner.agent is not agent:
            runner = AppAgentRunner(agent)
            _RUNNERS[agent.key] = runner
        return runner


def runner_snapshots() -> list[dict]:
    with _RUNNERS_LOCK:
        return [runner.snapshot() for runner in _RUNNERS.values()]


def reset_runners() -> None:
    with _RUNNERS_LOCK:
        _RUNNERS.clear()


def agent_for(identity) -> AppAgent:
    key = identity.get("key", "") if isinstance(identity, dict) else getattr(identity, "key", "")
    category = (identity.get("category", "") if isinstance(identity, dict)
                else getattr(identity, "category", ""))
    agent = _EXTERNAL.get(str(key or "")) or _BY_KEY.get(str(key or ""))
    if agent:
        return agent
    external_category = next((item for item in _EXTERNAL.values()
                              if item.category == str(category or "")), None)
    return (external_category or _BY_CATEGORY.get(str(category or ""))
            or _BY_KEY["generic"])
