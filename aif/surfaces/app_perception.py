"""Perceive what an application actually does, from observed UI evidence.

Category templates ("games can start a match") are not enough.  This module
turns *observed* evidence — AT-SPI affordance names, OCR'd screen text and the
app's own desktop metadata — into a short, grounded function list for the
current app.  A model may refine the list, but deterministic rules always
provide a fallback, so the result never depends on a hallucinated capability.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .apps import AppIdentity, describe_app

# Observed label -> concrete function.  Ordered; first match wins.
_FUNCTION_RULES: tuple[tuple[str, re.Pattern], ...] = (
    ("开始对局", re.compile(r"开始游戏|开始比赛|开始匹配|匹配|排位|快速游戏|对战|开局", re.I)),
    ("查看战绩", re.compile(r"战绩|历史记录|对局记录|统计|排行榜", re.I)),
    ("查英雄出装", re.compile(r"英雄|出装|铭文|技能|装备|攻略|教学", re.I)),
    ("继续对局", re.compile(r"继续游戏|继续对局|恢复|重连", re.I)),
    ("播放/切歌", re.compile(r"播放|暂停|下一首|上一首|切歌|歌单|播放列表", re.I)),
    ("看歌词", re.compile(r"歌词|lyrics", re.I)),
    ("查找/搜索", re.compile(r"搜索|查找|search|filter|筛选", re.I)),
    ("总结/划重点", re.compile(r"总结|摘要|划重点|圈重点|高亮|annotate|highlight", re.I)),
    ("编辑文档", re.compile(r"编辑|修订|插入|格式|保存|另存|export", re.I)),
    ("发送消息", re.compile(r"发送|提交|reply|send", re.I)),
    ("打开文件", re.compile(r"打开|新建|导入|upload|附件", re.I)),
    ("设置选项", re.compile(r"设置|偏好|options|settings", re.I)),
)


# Functions allowed per app category.  Anything outside this set is screen
# noise (e.g. our own chat window text mentioning OpenCode) and must not be
# presented as a capability of the focused app.
_CATEGORY_FUNCTIONS: dict[str, re.Pattern] = {
    "gaming": re.compile(r"对局|开局|匹配|排位|战绩|英雄|出装|铭文|技能|攻略|重赛|继续|复盘|举报|组队|开黑", re.I),
    "music": re.compile(r"播放|暂停|切歌|下一首|上一首|歌词|歌单|收藏|下载|音量|歌手|专辑", re.I),
    "video": re.compile(r"播放|暂停|下一集|字幕|倍速|评论|收藏|剧集|电影|番剧|直播", re.I),
    "docs": re.compile(r"总结|摘要|重点|批注|高亮|编辑|修订|插入|格式|保存|导出|阅读|翻译", re.I),
    "coding": re.compile(r"运行|调试|代码|编译|测试|终端|文件|搜索|解释|修改", re.I),
    "messaging": re.compile(r"消息|回复|发送|聊天|联系人|群|草稿|翻译|通话", re.I),
    "browsing": re.compile(r"搜索|打开|网页|链接|阅读|收藏|下载|翻译|标签", re.I),
    "other": re.compile(r".*", re.I),
}

_SELF_NOISE = re.compile(
    r"opencode|clavis|agent|harness|harness|总结页面|活动切换|翻译.*内容|"
    r"function|json|surface|thinking", re.I)


def filter_functions(functions: list[str], category: str) -> list[str]:
    pattern = _CATEGORY_FUNCTIONS.get(category, _CATEGORY_FUNCTIONS["other"])
    return [str(item).strip() for item in functions
            if str(item).strip() and pattern.search(str(item))]


def clean_evidence(text: str, category: str) -> str:
    """Drop self-referential/foreign lines from observed screen text."""
    kept = []
    for line in str(text or "").splitlines():
        if not line.strip():
            continue
        if _SELF_NOISE.search(line):
            continue
        if category == "gaming" and re.search(r"文档|总结|表格|写作", line, re.I):
            continue
        kept.append(line.strip())
    return "\n".join(kept)


@dataclass
class AppPerception:
    app: str
    functions: list[str] = field(default_factory=list)
    summary: str = ""
    source: str = "rules"  # rules | model | cached
    confidence: float = 0.0
    evidence: dict[str, Any] = field(default_factory=dict)
    ts: float = 0.0

    def as_dict(self) -> dict:
        return {"app": self.app, "functions": list(self.functions),
                "summary": self.summary, "source": self.source,
                "confidence": round(self.confidence, 3),
                "evidence": self.evidence, "ts": self.ts}


def functions_from_text(text: str, limit: int = 6) -> list[str]:
    """Extract concrete functions from observed UI labels (no model needed)."""
    found: list[str] = []
    for label, pattern in _FUNCTION_RULES:
        if pattern.search(text or "") and label not in found:
            found.append(label)
            if len(found) >= limit:
                break
    return found


def perceive_app(identity: AppIdentity, *, affordances: list[str] | None = None,
                 ocr_text: str = "", desktop_metadata: str = "",
                 model_fn: Callable[[str], dict | None] | None = None,
                 now: float | None = None) -> AppPerception:
    """Build a grounded perception from observed evidence."""
    clean_ocr = clean_evidence(ocr_text, identity.category)
    clean_affordances = [item for item in (affordances or [])
                         if item and not _SELF_NOISE.search(str(item))]
    observed = " ".join([
        " ".join(str(item) for item in clean_affordances),
        clean_ocr,
        desktop_metadata,
    ]).strip()
    functions = filter_functions(functions_from_text(observed), identity.category)
    evidence = {"affordances": clean_affordances[:12],
                "ocr": clean_ocr[:300], "metadata": desktop_metadata[:200]}
    if not functions:
        # No clean observed affordance: fall back to declared capabilities,
        # clearly labelled as lower-confidence rather than pretending we saw it.
        functions = filter_functions(
            list(identity.verbs[:3] or identity.capabilities[:3]), identity.category)
        confidence = 0.4
    else:
        confidence = min(0.95, 0.55 + 0.08 * len(functions))

    summary = "、".join(functions) if functions else describe_app(identity)
    source = "rules"
    if model_fn and observed:
        prompt = (
            "你是桌面助手。下面是从当前应用界面真实观测到的按钮/文字/元数据，"
            "请只依据这些证据，列出这个应用此刻真正能做的 2-5 件具体事情。\n"
            "只输出 JSON：{\"functions\":[\"...\"],\"summary\":\"一句话\"}\n"
            "证据：" + observed[:1200])
        try:
            parsed = model_fn(prompt)
            if parsed:
                refined = filter_functions(
                    [str(item).strip() for item in (parsed.get("functions") or [])
                     if str(item).strip()], identity.category)[:5]
                if refined:
                    functions = refined
                    summary = str(parsed.get("summary") or "、".join(refined))
                    source = "model"
                    confidence = max(confidence, 0.85)
        except Exception:
            pass

    return AppPerception(app=identity.name, functions=functions, summary=summary,
                         source=source, confidence=confidence, evidence=evidence,
                         ts=float(now if now is not None else time.time()))
