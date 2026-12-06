"""L4 surface: application identity and capability registry.

The activity bubble used to describe every focused window as a generic
"activity switch".  A companion cannot talk about what the user is doing until
it knows *which* program is in focus and what that program can actually do.

This module is deliberately cheap and local: it resolves an app from the data
the shell already has (niri focused-window: ``app_id`` + ``title``) plus the
installed desktop entries.  It never takes a screenshot or calls a model.
Vision/UI-tree adapters can be added later without changing the public
``resolve_app()`` contract consumed by activity recording and recommendations.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Callable, Iterable

# A window can match both its container (Chrome) and its content (Bilibili).
# Content wins for recommendation purposes: that is what the user is *doing*.
_CURATED: tuple[tuple[str, str, str, str, tuple[str, ...], tuple[str, ...], str, str], ...] = (
    # key, name, category, pattern, capabilities, verbs, companion, description
    ("qq_speed", "QQ飞车", "gaming",
     r"speedmobile|qq飞车|\b飞车\b",
     ("race", "match", "replay", "encourage"), ("开始一局", "看战绩", "查攻略"),
     "game_together", "竞速游戏：可以开局、重赛、复盘；适合查攻略和鼓励"),
    ("honor_of_kings", "王者荣耀", "gaming",
     r"sgame|王者荣耀|\b王者\b|honor.of.kings",
     ("match", "rank", "replay", "encourage"), ("开始一局", "看战绩", "查攻略"),
     "game_together", "MOBA 游戏：可以开局、排位、复盘；适合聊战术和鼓励"),
    ("genshin", "原神", "gaming",
     r"genshin|原神|yuanshen",
     ("explore", "quest", "encourage"), ("开始一局", "查攻略", "读内容"),
     "game_together", "开放世界游戏：可以探索、做任务、查攻略"),
    ("yanyun", "燕云十六声", "gaming",
     r"yyslscn|燕云十六声",
     ("explore", "quest", "encourage"), ("开始一局", "查攻略", "读内容"),
     "game_together", "开放世界游戏：可以探索、做任务、查攻略"),
    ("minecraft", "我的世界", "gaming",
     r"minecraft|我的世界",
     ("build", "explore", "encourage"), ("开始一局", "查攻略", "读内容"),
     "game_together", "沙盒游戏：可以建造、探索、查配方"),
    ("game_generic", "游戏", "gaming",
     r"steam|\bgame\b|pubg|和平精英|英雄联盟|\blol\b|dota|godot|unity|epic",
     ("play", "match", "encourage"), ("开始一局", "查攻略", "看战绩"),
     "game_together", "游戏：可以开局、查攻略、复盘"),
    ("qq_music", "QQ音乐", "music",
     r"qqmusic|qq音乐",
     ("play", "next", "lyrics", "comment"), ("播放音乐", "切歌", "看歌词"),
     "music_together", "音乐播放器：可以播放、切歌、看歌词；适合边听边聊"),
    ("netease_music", "网易云音乐", "music",
     r"netease|cloudmusic|网易云",
     ("play", "next", "lyrics", "comment"), ("播放音乐", "切歌", "看歌词"),
     "music_together", "音乐播放器：可以播放、切歌、看歌词；适合边听边聊"),
    ("spotify", "Spotify", "music",
     r"spotify",
     ("play", "next", "lyrics"), ("播放音乐", "切歌", "看歌词"),
     "music_together", "音乐播放器：可以播放、切歌、看歌词"),
    ("kugou", "酷狗音乐", "music",
     r"kugou|酷狗",
     ("play", "next", "lyrics"), ("播放音乐", "切歌", "看歌词"),
     "music_together", "音乐播放器：可以播放、切歌、看歌词"),
    ("music_generic", "音乐", "music",
     r"\bmusic\b|音乐|\bsong\b|歌曲|\bmp3\b|\bflac\b|rhythmbox|audacious|celluloid",
     ("play", "next", "lyrics"), ("播放音乐", "切歌", "看歌词"),
     "music_together", "音乐播放器：可以播放、切歌、看歌词"),
    ("bilibili", "哔哩哔哩", "video",
     r"bilibili|哔哩哔哩|b站",
     ("play", "next", "danmaku", "comment"), ("继续播放", "看评论", "搜索"),
     "video_together", "视频站：可以播放、看评论；适合边看边聊"),
    ("youtube", "YouTube", "video",
     r"youtube|youtu\.be",
     ("play", "next", "comment"), ("继续播放", "看评论", "搜索"),
     "video_together", "视频站：可以播放、看评论；适合边看边聊"),
    ("douyin", "抖音", "video",
     r"douyin|抖音",
     ("play", "next", "comment"), ("继续播放", "看评论"),
     "video_together", "短视频：可以播放、看评论；适合边看边聊"),
    ("video_generic", "视频", "video",
     r"\bvideo\b|视频|电影|番剧|腾讯视频|iqiyi|爱奇艺|youku|优酷|\bvlc\b|\bmpv\b|\biina\b|potplayer",
     ("play", "next", "subtitle"), ("继续播放", "看评论", "搜索"),
     "video_together", "视频播放器：可以播放、调字幕；适合边看边聊"),
    ("office", "文档", "docs",
     r"wps|libreoffice|soffice|onlyoffice|\bword\b|\bexcel\b|powerpoint|"
     r"\.docx?|\.xlsx?|\.pptx?|文档|表格|演示|\bpdf\b",
     ("read", "summarize", "highlight", "write"), ("划重点", "总结", "编辑"),
     "doc_together", "办公文档：可以读、总结、划重点、编辑；适合一起梳理内容"),
    ("opencode", "OpenCode", "coding",
     r"opencode|ai\.opencode|codex-desktop|\bcodex\b",
     ("edit", "run", "debug", "review"), ("运行", "编辑", "读内容"),
     "focus_nudge", "代码智能体：可以编辑、运行、调试、审查代码；长时间使用适合提醒休息"),
    ("editor", "代码编辑器", "coding",
     r"vscode|visual.studio.code|cursor|jetbrains|pycharm|goland|idea|"
     r"sublime|neovim|\bnvim\b|\bvim\b|\bkate\b|gedit|mousepad|gnome-text-editor|"
     r"pluma|leafpad|\bzed\b|\bcode\b",
     ("edit", "run", "debug", "review"), ("运行", "编辑", "读内容"),
     "focus_nudge", "代码编辑器：可以编辑、运行、调试；长时间使用适合提醒休息"),
    ("terminal", "终端", "coding",
     r"alacritty|wezterm|konsole|gnome-terminal|\bxterm\b|terminator|tilix|"
     r"\bterminal\b|\bkitty\b|\bluma\b|\bsh\b",
     ("shell", "run", "inspect"), ("运行", "读内容"),
     "focus_nudge", "终端：可以执行命令、查看输出"),
    ("wechat", "微信", "messaging",
     r"wechat|weixin|微信",
     ("read", "reply", "draft"), ("草拟回复", "读内容"),
     "chat_together", "聊天工具：可以草拟回复、整理消息；不适合主动朗读隐私内容"),
    ("qq", "QQ", "messaging",
     r"(^|[^a-z])qq([^a-z]|$)|qq.desktop|\bqq\b",
     ("read", "reply", "draft"), ("草拟回复", "读内容"),
     "chat_together", "聊天工具：可以草拟回复、整理消息"),
    ("messaging_generic", "聊天", "messaging",
     r"telegram|whatsapp|dingtalk|钉钉|wemeet|飞书|\blark\b|feishu|slack|discord",
     ("read", "reply", "draft"), ("草拟回复", "读内容"),
     "chat_together", "聊天工具：可以草拟回复、整理消息"),
    ("browser", "浏览器", "browsing",
     r"chrome|chromium|firefox|\bedge\b|browser|webkit|safari|opera",
     ("search", "navigate", "read", "summarize"), ("搜索", "读内容", "总结"),
     "browse_together", "浏览器：可以搜索、打开网页、读页面；适合陪你查资料"),
)

_COMPILED = tuple(
    (key, name, category, re.compile(pattern, re.I), capabilities, verbs, companion, description)
    for key, name, category, pattern, capabilities, verbs, companion, description in _CURATED
)

_CATEGORY_CAPABILITIES = {
    "gaming": ("play", "match", "encourage"),
    "music": ("play", "next", "lyrics"),
    "video": ("play", "next", "subtitle"),
    "docs": ("read", "summarize", "highlight", "write"),
    "coding": ("edit", "run", "debug"),
    "messaging": ("read", "reply", "draft"),
    "browsing": ("search", "navigate", "summarize"),
    "other": ("ask",),
}

_CATEGORY_COMPANION = {
    "gaming": "game_together",
    "music": "music_together",
    "video": "video_together",
    "docs": "doc_together",
    "coding": "focus_nudge",
    "messaging": "chat_together",
    "browsing": "browse_together",
    "other": "general",
}

_CATEGORY_DESCRIPTION = {
    "gaming": "游戏：可以开局、查攻略、复盘",
    "music": "音乐播放器：可以播放、切歌、看歌词",
    "video": "视频应用：可以播放、看评论",
    "docs": "文档应用：可以读、总结、划重点",
    "coding": "代码工具：可以编辑、运行、调试",
    "messaging": "聊天工具：可以草拟回复",
    "browsing": "浏览器：可以搜索、读页面",
    "other": "普通应用：可以询问用户想做什么",
}

_TITLE_HINTS: tuple[tuple[str, re.Pattern], ...] = (
    ("music", re.compile(r"歌词|播放列表|正在播放|\.mp3|\.flac|\.m4a", re.I)),
    ("gaming", re.compile(r"游戏|对局|胜率|战绩|副本|段位|fps", re.I)),
    ("video", re.compile(r"视频|电影|番剧|剧集|字幕|倍速", re.I)),
    ("docs", re.compile(r"文档|表格|\.docx?|\.xlsx?|\.pptx?|\.pdf", re.I)),
)

_KNOWN_TOKENS = {
    "opencode": "OpenCode", "codex": "Codex", "speedmobile": "QQ飞车",
    "sgame": "王者荣耀", "yyslscn": "燕云十六声", "wpsoffice": "WPS",
    "chrome": "Chrome", "firefox": "Firefox", "wechat": "微信",
}


def _norm(value: str) -> str:
    value = str(value or "").casefold()
    value = re.sub(r"\.desktop\b", "", value)
    return re.sub(r"[^a-z0-9]+", "", value)


def clean_app_id(value: str) -> str:
    """Turn a desktop/window id into something a human can read."""
    value = str(value or "").strip()
    if not value:
        return ""
    for _ in range(3):
        if value.casefold().endswith(".desktop"):
            value = value[:-8]
    # Reverse-DNS ids (com.google.Chrome, ai.opencode) carry the product name
    # in the final segment; hyphenated names (google-chrome) have no dots.
    leaf = value.rsplit("/", 1)[-1].rsplit(".", 1)[-1]
    token = leaf.casefold()
    if token in _KNOWN_TOKENS:
        return _KNOWN_TOKENS[token]
    parts = [part for part in re.split(r"[-_]+", leaf) if part]
    parts = [part.upper() if len(part) <= 3 else part[:1].upper() + part[1:] for part in parts]
    return " ".join(parts) or "当前应用"


@dataclass(frozen=True)
class AppIdentity:
    key: str
    name: str
    category: str
    capabilities: tuple[str, ...]
    verbs: tuple[str, ...]
    companion: str
    description: str
    confidence: float
    source: str  # curated | desktop | process | title | window
    app_id: str = ""
    title: str = ""
    evidence: tuple[tuple[str, str], ...] = ()

    def as_dict(self) -> dict:
        data = asdict(self)
        data["capabilities"] = list(self.capabilities)
        data["verbs"] = list(self.verbs)
        data["evidence"] = [{"signal": key, "value": value} for key, value in self.evidence]
        return data

    def can(self, capability: str) -> bool:
        return capability in self.capabilities


def _process_evidence(pid: int) -> dict:
    """Read the real executable behind a window from /proc, not its title."""
    if not pid or int(pid) <= 0:
        return {}
    root = Path("/proc") / str(int(pid))
    try:
        exe = (root / "exe").resolve(strict=False).name
    except OSError:
        exe = ""
    argv = ""
    try:
        argv = (root / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "replace").strip()
    except OSError:
        pass
    comm = ""
    try:
        comm = (root / "comm").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        pass
    parent = ""
    try:
        stat = (root / "stat").read_text(encoding="utf-8", errors="replace")
        ppid = int(stat.rsplit(")", 1)[1].split()[1])
        parent = (Path("/proc") / str(ppid) / "comm").read_text(
            encoding="utf-8", errors="replace").strip()
    except (OSError, ValueError, IndexError):
        pass
    return {"exe": exe, "argv": argv, "comm": comm, "parent": parent}


def _desktop_metadata(entry: dict) -> dict:
    """Read the full desktop entry: real function description and categories."""
    path = str((entry or {}).get("path") or "")
    if not path:
        return {}
    section: dict[str, str] = {}
    in_entry = False
    try:
        for raw in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if line.startswith("["):
                in_entry = line == "[Desktop Entry]"
                continue
            if not in_entry or "=" not in line or line.startswith("#"):
                continue
            key, value = line.split("=", 1)
            section[key.strip()] = value.strip()
    except OSError:
        return {}
    return {
        "name": section.get("Name[zh_CN]") or section.get("Name") or "",
        "comment": section.get("Comment[zh_CN]") or section.get("Comment") or "",
        "generic": section.get("GenericName[zh_CN]") or section.get("GenericName") or "",
        "categories": section.get("Categories") or "",
        "keywords": section.get("Keywords") or "",
        "startup_wm_class": section.get("StartupWMClass") or "",
        "exec": section.get("Exec") or "",
    }


_FREEDESKTOP = (
    ("gaming", re.compile(r"Game|ActionGame|AdventureGame|RolePlaying|Simulation|StrategyGame|SportsGame", re.I)),
    ("coding", re.compile(r"Development|IDE|Compiler|TerminalEmulator|Building|Debugger", re.I)),
    ("docs", re.compile(r"Office|WordProcessor|Spreadsheet|Presentation|PDF|Document|Viewer|TextEditor", re.I)),
    ("messaging", re.compile(r"InstantMessaging|Chat|Email|IRCClient|Telephony", re.I)),
    ("browsing", re.compile(r"WebBrowser|Browser|Network", re.I)),
    ("music", re.compile(r"Audio|Music|Player", re.I)),
    ("video", re.compile(r"Video|Player|Multimedia", re.I)),
)


def _category_from_metadata(meta: dict, process: dict, app_id: str, title: str) -> tuple[str, float]:
    text = " ".join((meta.get("categories") or "", meta.get("keywords") or "",
                     meta.get("comment") or "", meta.get("generic") or "",
                     process.get("exe") or "", process.get("argv") or "",
                     app_id, title))
    for category, pattern in _FREEDESKTOP:
        if pattern.search(text):
            if category in ("music", "video") and not re.search(
                    r"music|audio|video|media|player|音乐|视频|歌曲", text, re.I):
                continue
            return category, 0.85
    for category, pattern in _TITLE_HINTS:
        if pattern.search(title):
            return category, 0.55
    return "other", 0.0


def _from_category(key: str, name: str, category: str, *, confidence: float,
                   source: str, app_id: str = "", title: str = "",
                   description: str = "", evidence: tuple = ()) -> AppIdentity:
    return AppIdentity(
        key=key or category, name=name or "当前应用", category=category,
        capabilities=_CATEGORY_CAPABILITIES.get(category, ("ask",)),
        verbs=(), companion=_CATEGORY_COMPANION.get(category, "general"),
        description=description or _CATEGORY_DESCRIPTION.get(category, "普通应用"),
        confidence=confidence, source=source, app_id=app_id, title=title,
        evidence=evidence)


def resolve_app(window: dict | None, installed: Iterable[dict] | None = None) -> AppIdentity:
    """Public resolver: multi-provider fusion (desktop + Android + process)."""
    from .app_identity import resolve_identity
    return resolve_identity(window, installed)


def _resolve_legacy(window: dict | None, installed: Iterable[dict] | None = None) -> AppIdentity:
    """Original single-pass resolver, kept as a reference/fallback."""
    window = window if isinstance(window, dict) else {}
    app_id = str(window.get("app_id") or window.get("appId") or "")
    title = str(window.get("title") or "")
    android_package = str(window.get("android_package") or "")
    android_activity = str(window.get("android_activity") or "")
    if android_package and (not app_id or app_id in ("org.quickshell", "unknown")):
        app_id = android_package
    process = _process_evidence(int(window.get("pid") or 0))
    evidence: list[tuple[str, str]] = []
    if process.get("exe"):
        evidence.append(("process", process["exe"]))
    if process.get("parent"):
        evidence.append(("parent", process["parent"]))

    haystack = " ".join((app_id, title, android_package, android_activity,
                         process.get("exe") or "", process.get("argv") or "",
                         process.get("comm") or ""))
    curated_hit = None
    if haystack.strip():
        for key, name, category, pattern, capabilities, verbs, companion, description in _COMPILED:
            if pattern.search(haystack):
                strong = bool(pattern.search(app_id) or pattern.search(android_package)
                              or pattern.search(process.get("exe") or ""))
                curated_hit = (key, name, category, capabilities, verbs, companion, description, strong)
                evidence.append(("curated", name))
                break

    entry = None
    if installed:
        needles = [_norm(value) for value in (app_id, title, process.get("exe"),
                                              process.get("comm")) if value]
        for candidate in installed:
            if not isinstance(candidate, dict):
                continue
            keys = [_norm(candidate.get("id")), _norm(candidate.get("name")),
                    _norm(candidate.get("startup_wm_class"))]
            if candidate.get("command"):
                keys.append(_norm(str(candidate["command"]).split()[-1]))
            if any(key and len(key) >= 4 and any(key == needle or key in needle or needle in key
                                                for needle in needles) for key in keys):
                entry = candidate
                evidence.append(("desktop", str(candidate.get("id") or candidate.get("name"))))
                break

    meta = _desktop_metadata(entry) if entry else {}
    if meta.get("comment"):
        evidence.append(("comment", meta["comment"]))
    category, meta_confidence = _category_from_metadata(meta, process, app_id, title)
    if category != "other":
        evidence.append(("category", category))

    curated_name = curated_hit[1] if curated_hit else ""
    # A curated match on the real window app_id/title outranks a desktop entry
    # matched only through a wrapper process (e.g. droidloom-wayland or a
    # terminal). Otherwise the wrapper would rename the actual application.
    name = curated_name or meta.get("name") or (str(entry.get("name") or "") if entry else "")
    if not name:
        name = clean_app_id(process.get("exe") or app_id) or ("当前窗口" if title else "当前应用")
    if curated_hit:
        description = (curated_hit[7] if curated_hit[7]
                       else (meta.get("comment") or curated_hit[7]))
    else:
        description = meta.get("comment") or meta.get("generic") or ""

    if curated_hit:
        key, curated_name, curated_category, capabilities, verbs, companion, curated_desc, strong = curated_hit
        # The curated identity describes the actual app; metadata categories
        # from a wrapper process must not silently reclassify it.
        category = curated_category
        generic_names = {"浏览器", "游戏", "音乐", "视频", "聊天", "代码编辑器", "终端", "文档"}
        display_name = name or curated_name
        if display_name in generic_names and app_id:
            display_name = clean_app_id(app_id) or display_name
        identity = AppIdentity(
            key=key, name=display_name, category=category,
            capabilities=capabilities if category == curated_category else _CATEGORY_CAPABILITIES.get(category, ("ask",)),
            verbs=verbs if category == curated_category else (),
            companion=companion if category == curated_category else _CATEGORY_COMPANION.get(category, "general"),
            description=description or curated_desc,
            confidence=min(0.98, (0.88 if strong else 0.72) + meta_confidence + 0.05 * len(evidence)),
            source="process" if process.get("exe") else "curated",
            app_id=app_id, title=title, evidence=tuple(evidence))
        return identity

    if category != "other":
        return _from_category(_norm(name) or category, name, category,
                              confidence=min(0.95, 0.45 + meta_confidence + 0.07 * len(evidence)),
                              source="desktop" if entry else "process",
                              app_id=app_id, title=title, description=description,
                              evidence=tuple(evidence))

    source = "process" if process.get("exe") else ("desktop" if entry else "window")
    return _from_category(_norm(app_id) or "window", name, "other",
                          confidence=min(0.6, 0.07 * len(evidence)),
                          source=source, app_id=app_id, title=title,
                          description=description, evidence=tuple(evidence))


_APP_PROFILES = {
    "gaming": {"tools": ("web_search", "open_url", "app_task", "capture_screen"),
               "observation": "a11y", "tone": "轻快、鼓励、不打断操作",
               "plan_style": "guide_then_act"},
    "music": {"tools": ("app_task", "capture_screen", "web_search"),
              "observation": "window", "tone": "温和、一起听",
              "plan_style": "play_then_chat"},
    "video": {"tools": ("app_task", "capture_screen", "web_search"),
              "observation": "window", "tone": "安静陪看、不剧透",
              "plan_style": "watch_together"},
    "docs": {"tools": ("annotate_document", "read_focused_app_text", "app_task"),
             "observation": "a11y", "tone": "先征询再动手",
             "plan_style": "inspect_then_act"},
    "coding": {"tools": ("app_task", "read_focused_app_text", "capture_screen",
                         "web_search", "open_url"),
               "observation": "a11y", "tone": "直接、少打扰",
               "plan_style": "inspect_then_act"},
    "messaging": {"tools": ("app_task", "capture_screen"),
                  "observation": "a11y", "tone": "克制、不朗读隐私",
                  "plan_style": "draft_only"},
    "browsing": {"tools": ("web_search", "open_url", "read_url", "capture_screen"),
                 "observation": "a11y", "tone": "简洁",
                 "plan_style": "search_then_read"},
    "other": {"tools": ("app_task", "capture_screen", "web_search"),
              "observation": "window", "tone": "中性",
              "plan_style": "act"},
}


def app_profile(identity: AppIdentity) -> dict:
    """Per-app-agent policy: which tools, observation and tone to use."""
    profile = dict(_APP_PROFILES.get(identity.category, _APP_PROFILES["other"]))
    profile["category"] = identity.category
    profile["app"] = identity.name
    profile["capabilities"] = list(identity.capabilities)
    return profile


def describe_app(identity: AppIdentity) -> str:
    """A short grounding sentence for prompts and recommendation reasons."""
    parts = [f"你正在用{identity.name}（{identity.description}）"]
    if identity.capabilities:
        parts.append("可以：" + "、".join(identity.verbs[:3] or list(identity.capabilities[:4])))
    if identity.source in ("process", "desktop"):
        parts.append("识别依据：" + "/".join(signal for signal, _ in identity.evidence[:3]))
    return "，".join(parts) + "。"


def classify(app_id: str, title: str = "", installed: Iterable[dict] | None = None) -> str:
    """Category for activity records; kept stable for existing callers."""
    return resolve_app({"app_id": app_id, "title": title}, installed).category
