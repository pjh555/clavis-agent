"""L5 - Interaction & Intent Runtime.

Turns fused observations into a semantic ``Intent`` and tracks the interaction
state machine.  Classification is deliberately rule-first: it is fast, local,
explainable and works with no model at all.  An optional model-assisted
classifier can refine low-confidence results, but the framework never depends
on it.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from .perception import Observation, extract_references
from .protocol import (
    Intent, IntentKind, InteractionContext, ObjectReference, TerminalKind, new_id,
)


class InteractionState(str):
    IDLE = "idle"
    PERCEIVING = "perceiving"
    FUSING = "fusing"
    INTERPRETING = "interpreting"
    PLANNING = "planning"
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    EXECUTING = "executing"
    FEEDBACK = "feedback"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


_TRANSITIONS: dict[str, set[str]] = {
    InteractionState.IDLE: {InteractionState.PERCEIVING, InteractionState.CANCELLED},
    InteractionState.PERCEIVING: {InteractionState.FUSING, InteractionState.FAILED,
                                  InteractionState.CANCELLED},
    InteractionState.FUSING: {InteractionState.INTERPRETING, InteractionState.FAILED,
                              InteractionState.CANCELLED},
    InteractionState.INTERPRETING: {InteractionState.PLANNING, InteractionState.DONE,
                                    InteractionState.FAILED, InteractionState.CANCELLED},
    InteractionState.PLANNING: {InteractionState.AWAITING_CONFIRMATION, InteractionState.EXECUTING,
                                InteractionState.DONE, InteractionState.FAILED,
                                InteractionState.CANCELLED},
    InteractionState.AWAITING_CONFIRMATION: {InteractionState.EXECUTING, InteractionState.CANCELLED,
                                             InteractionState.FAILED},
    InteractionState.EXECUTING: {InteractionState.FEEDBACK, InteractionState.FAILED,
                                 InteractionState.CANCELLED},
    InteractionState.FEEDBACK: {InteractionState.DONE, InteractionState.PERCEIVING,
                                InteractionState.CANCELLED},
    InteractionState.DONE: {InteractionState.IDLE, InteractionState.PERCEIVING},
    InteractionState.FAILED: {InteractionState.IDLE, InteractionState.PERCEIVING},
    InteractionState.CANCELLED: {InteractionState.IDLE, InteractionState.PERCEIVING},
}


@dataclass
class StateTransition:
    at: float
    state: str
    event: str
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"at": self.at, "state": self.state, "event": self.event, "meta": self.meta}


class InteractionStateMachine:
    def __init__(self):
        self.state = InteractionState.IDLE
        self.trace: list[StateTransition] = []

    def transition(self, state: str, event: str = "", **meta) -> str:
        if state not in _TRANSITIONS.get(self.state, set()) and state != self.state:
            # Keep the state machine forgiving at the boundary: a late event
            # must not crash a user turn.  Record the attempted transition.
            self.trace.append(StateTransition(time.time(), self.state, event,
                                              {"rejected": state, **meta}))
            return self.state
        self.state = state
        self.trace.append(StateTransition(time.time(), state, event, dict(meta)))
        return state

    def reset(self) -> None:
        self.state = InteractionState.IDLE


# ---------------------------------------------------------------------------
# Object reference resolution
# ---------------------------------------------------------------------------


class ObjectResolver:
    """Resolve deictic and explicit references against the interaction context.

    Supported examples:
      * "打开它" / "open it"    -> the active window or last mentioned object
      * "刚才那个文件"           -> most recent file object
      * "当前窗口" / "this window" -> active window
      * application names mentioned in the environment snapshot
    """

    DEICTIC = re.compile(r"(这个|那个|它|刚才的?|this|that|it)\b", re.I)
    ACTIVE = re.compile(r"(当前窗口|这个窗口|active window|current window|this window)", re.I)
    LAST_FILE = re.compile(r"(刚才的?文件|那个文件|last file|that file)", re.I)

    def resolve(self, text: str, context: InteractionContext,
                explicit: Iterable[ObjectReference] | None = None) -> list[ObjectReference]:
        refs: list[ObjectReference] = list(explicit or [])
        refs.extend(extract_references(text))
        objects = list(context.objects or [])

        def add_unique(value: ObjectReference) -> None:
            if not any(existing.kind == value.kind and existing.uri == value.uri
                       and existing.label == value.label for existing in refs):
                refs.append(value)

        if self.ACTIVE.search(text or ""):
            active = next((obj for obj in objects if obj.kind == "window"
                           and obj.attributes.get("focused")), None)
            if active:
                add_unique(active)
            elif context.active_window:
                add_unique(ObjectReference(kind="window", label=context.active_window,
                                           attributes={"source": "context"}))
        if self.LAST_FILE.search(text or ""):
            file_obj = next((obj for obj in reversed(objects) if obj.kind == "file"), None)
            if file_obj:
                add_unique(file_obj)
        if self.DEICTIC.search(text or ""):
            candidate = (next((obj for obj in objects if obj.attributes.get("focused")), None)
                         or (objects[-1] if objects else None))
            if candidate:
                add_unique(candidate)
            elif context.active_window:
                add_unique(ObjectReference(kind="window", label=context.active_window,
                                           attributes={"source": "context"}))
        # Application mentions from the environment snapshot.
        for app in context.environment.get("installed_apps", [])[:200]:
            name = str(app.get("name") or "")
            if name and name in (text or ""):
                add_unique(ObjectReference(kind="app", label=name,
                                           uri=str(app.get("id") or ""),
                                           attributes={"source": "environment"}))
        return refs


# ---------------------------------------------------------------------------
# Rule-based classifier
# ---------------------------------------------------------------------------


@dataclass
class Rule:
    kind: IntentKind
    pattern: re.Pattern
    confidence: float
    slots: Callable[[re.Match, str], dict] | None = None


def _clean_name(value: str) -> str:
    return re.sub(r"^[「“\"']|[」”\"']$", "", (value or "").strip())


def _app_slots(match: re.Match, text: str) -> dict:
    name = _clean_name(match.group("name") if "name" in match.groupdict() else "")
    name = re.sub(r"^(一下|下|一个|个)\s*", "", name)
    # "打开QQ音乐播放许嵩的歌" names the app \"QQ音乐\"; do not pass the
    # whole sentence to open_app and launch an unrelated fuzzy match.
    parts = re.split(r"(?:并|然后|再|，|,)?\s*(?:播放|听|搜索|搜|发消息|发送|下单|购买|"
                     r"点赞|关注|评论|收藏|选择|点开|切换到|查看|浏览|预约|报名|输入|说|"
                    r"发一句|发条|发个|发消息|发文字|告诉|"
    r"总结|编辑|润色|改写|翻译|校对|整理|导出|打印|重命名|"
                     r"总结|编辑|润色|改写|翻译|校对|整理)\s*",
                     name, maxsplit=1)
    # "打开浏览器" contains the action verb inside the app name.  Only strip
    # the suffix when a non-empty app name remains before the action.
    if parts[0].strip():
        name = re.sub(r"(?:并|然后|再|，|,)?\s*$", "", parts[0])
    name = re.sub(r"\s*(吧|呢|啊|谢谢)$", "", name)
    return {"name": name.strip()}


def _query_slots(match: re.Match, text: str) -> dict:
    query = match.group("query") if "query" in match.groupdict() else ""
    return {"query": _clean_name(query)}


def _doc_slots(match: re.Match, text: str) -> dict:
    lowered = (text or "").lower()
    fmt = "docx"
    if "ppt" in lowered or "演示" in lowered or "幻灯片" in lowered:
        fmt = "pptx"
    elif "pdf" in lowered:
        fmt = "pdf"
    elif "html" in lowered or "网页" in lowered:
        fmt = "html"
    title = _clean_name(match.group("title") if "title" in match.groupdict() else "")
    if not title:
        title = "新文档"
    return {"format": fmt, "title": title, "content": ""}


def _volume_slots(match: re.Match, text: str) -> dict:
    percent = re.search(r"(\d{1,3})\s*%?", text or "")
    return {"percent": int(percent.group(1)) if percent else None,
            "mute": bool(re.search(r"静音|mute", text or "", re.I))}


_LANGUAGE_HINTS = {
    "中文": "zh", "汉语": "zh", "简体": "zh", "chinese": "zh",
    "繁体": "zh-tw", "繁體": "zh-tw",
    "英文": "en", "英语": "en", "英語": "en", "english": "en",
    "日文": "ja", "日语": "ja", "日語": "ja", "japanese": "ja",
    "韩文": "ko", "韩语": "ko", "korean": "ko",
    "法文": "fr", "法语": "fr", "french": "fr",
    "德文": "de", "德语": "de", "german": "de",
    "西班牙文": "es", "西班牙语": "es", "spanish": "es",
    "俄文": "ru", "俄语": "ru", "russian": "ru",
}


def _target_language(text: str) -> str:
    lowered = (text or "").lower()
    for hint, code in _LANGUAGE_HINTS.items():
        if hint in lowered:
            return code
    match = re.search(r"(?:成|为|到|to)\s*([a-z]{2}(?:-[a-z]{2})?)", lowered)
    return match.group(1) if match else ""


def _translate_slots(match: re.Match, text: str) -> dict:
    screen = bool(re.search(r"(屏幕|全屏|选区|选中的?区域|截屏|screen|region)", text or "", re.I))
    explicit = ""
    quoted = re.search(r"[“\"「'](?P<value>[^”\"」']{1,2000})[”\"」']", text or "")
    if quoted:
        explicit = quoted.group("value")
    else:
        after = re.search(r"[：:]\s*(?P<value>.+)$", text or "")
        if after:
            explicit = after.group("value").strip()
    return {
        "mode": "screen" if screen else "text",
        "text": explicit,
        "target_language": _target_language(text),
    }


def _transfer_slots(match: re.Match, text: str) -> dict:
    lowered = (text or "").lower()
    if re.search(r"(接收|收文件|收照片|拉取|下载到|receive|pull|download)", lowered):
        direction = "receive" if re.search(r"(接收|收文件|收照片|receive|share)", lowered) \
            else "pull"
    else:
        direction = "send"
    quoted = re.search(r"[“\"「'](?P<value>[^”\"」']{1,400})[”\"」']", text or "")
    path = quoted.group("value") if quoted else ""
    if not path:
        absolute = re.search(r"(?P<path>/(?:[^\s，。；;]+))", text or "")
        path = absolute.group("path") if absolute else ""
    return {"direction": direction, "path": path,
            "device": (match.groupdict().get("device") or "").strip() if match.groupdict() else ""}


_OPEN_VERB = r"(?:打开|启动|运行|开一下|帮我开|open|launch|run)"
_RULES: list[Rule] = [
    Rule(IntentKind.CANCEL, re.compile(r"^(取消|算了|停止|别做了|cancel|stop|never mind)\b", re.I), 0.98),
    Rule(IntentKind.CONFIRM, re.compile(r"^(确认|确定|好的|可以|继续|是的|yes|confirm|go ahead|continue)\b", re.I), 0.95),
    Rule(IntentKind.TRANSFER,
         re.compile(r"(?:发送|传|推|分享|send|push|share|传输).{0,12}(?:文件|照片|图片|视频|file|photo|image|video)"
                    r"|(?:接收|收|拉取|receive|pull|download).{0,12}(?:文件|照片|file|photo)"
                    r"|(?:互传|传文件|transfer file)", re.I), 0.86, _transfer_slots),
    Rule(IntentKind.TRANSLATE,
         re.compile(r"(?:翻译|translate|译成|译成中文|译成英文)", re.I), 0.88,
         _translate_slots),
    Rule(IntentKind.APP_TASK,
         re.compile(r"(?:打开|启动|运行|开一下|帮我开|open|launch|run)\s*"
                    r"(?P<app>[^\s，。；;,]{1,36}?)\s*"
                    r"(?:并|然后|再|，|,|并且)?\s*"
                    r"(?P<action>播放|听|搜索|搜一下|查找|发送|发消息|下单|购买|加入购物车|"
                    r"点赞|关注|评论|收藏|选择|点开|切换到|查看|浏览|预约|报名|输入|说|"
                    r"发一句|发条|发个|发消息|发文字|告诉|"
    r"总结|编辑|润色|改写|翻译|校对|整理|导出|打印|重命名|"
                    r"play|search|send|buy|find|watch|follow|like|comment)|"
                    r"(?:在|用)\s*(?P<app2>[^\s，。；;,]{1,36}?)\s*"
                    r"(?:里|上|中|app|应用)?\s*"
                    r"(?P<action2>播放|听|搜索|搜|查找|发送|发消息|下单|购买|点赞|关注|评论|收藏|选择|点开|"
                    r"play|search|send|buy|find)", re.I), 0.86),
    Rule(IntentKind.SEARCH_WEB,
         re.compile(r"(?:搜索|搜一下|搜搜|查一下|查查|帮我查|search(?:\s+for)?|look\s+up|google)\s*[：: ]*"
                    r"(?P<query>.+)", re.I), 0.9, _query_slots),
    Rule(IntentKind.READ_URL,
         re.compile(r"(?:读一下|阅读|看看|总结|分析|read|summarize)\s*(?P<url>https?://\S+)|"
                    r"(?P<url2>https?://\S+).{0,12}(?:读一下|阅读|看看|总结|分析|read|summarize)", re.I),
         0.9,
         lambda m, t: {"url": (m.groupdict().get("url") or m.groupdict().get("url2") or "").rstrip(".,);]")}),
    Rule(IntentKind.CREATE_DOCUMENT,
         re.compile(r"(?:生成|创建|写|做|整理|create|make|write|generate).{0,24}"
                    r"(?P<title>[^，。；;\n]{1,40})?(?:文档|报告|演示|幻灯片|word|ppt|pdf|html)", re.I), 0.82,
         _doc_slots),
    Rule(IntentKind.OPEN_URL,
         re.compile(r"(?:打开|访问|open|visit)\s*(?P<url>https?://\S+)", re.I), 0.92,
         lambda m, t: {"url": m.group("url").rstrip(".,);]")}),
    Rule(IntentKind.OPEN_APP,
         re.compile(_OPEN_VERB + r"\s*(?P<name>[^，。；;\n]{1,40})", re.I), 0.78, _app_slots),
    Rule(IntentKind.APP_TASK,
         re.compile(r"(滚动|滑动|下滑|上滑|翻页|scroll|swipe)", re.I), 0.72),
    Rule(IntentKind.CONTROL_WINDOW,
         re.compile(r"(?P<action>关闭|最小化|最大化|聚焦|切换|全屏|close|minimi[sz]e|maximi[sz]e|focus|"
                    r"switch|fullscreen).{0,12}(?:窗口|window)?", re.I), 0.76,
         lambda m, t: {"action": (m.group("action") or "").lower()}),
    Rule(IntentKind.INPUT_TEXT,
         re.compile(r"(?:输入|键入|打字|type)\s*[：: ]*(?P<text>.+)", re.I), 0.88,
         lambda m, t: {"text": (m.group("text") or "").strip()}),
    Rule(IntentKind.CLIPBOARD,
         re.compile(r"(剪贴板|复制|粘贴|clipboard|copy|paste)", re.I), 0.8,
         lambda m, t: {"action": "paste" if re.search(r"粘贴|paste", t, re.I) else
                                 ("read" if re.search(r"读|read", t, re.I) else "copy")}),
    Rule(IntentKind.AUDIO_CONTROL,
         re.compile(r"(音量|声音|静音|volume|mute|speaker)", re.I), 0.8, _volume_slots),
    Rule(IntentKind.ANDROID_ACTION,
         re.compile(r"(安卓|手机|android|adb|droidloom)", re.I), 0.72,
         lambda m, t: {"action": "inspect"}),
    Rule(IntentKind.SYSTEM_STATUS,
         re.compile(r"(状态|内存|cpu|电量|磁盘|电池|status|memory|battery|disk)", re.I), 0.7),
]


class IntentClassifier:
    def classify(self, text: str) -> Intent:
        text = (text or "").strip()
        if not text:
            return Intent(kind=IntentKind.UNKNOWN, confidence=0.0, utterance=text, needs_plan=False)
        for rule in _RULES:
            match = rule.pattern.search(text)
            if not match:
                continue
            slots = {}
            if rule.slots:
                try:
                    slots = rule.slots(match, text)
                except (IndexError, AttributeError):
                    slots = {}
            # Guard: window/status/list commands are not app launches even
            # when they contain "open" (e.g. "列出当前打开的窗口").
            if rule.kind is IntentKind.OPEN_APP and re.search(
                    r"https?://|文件|文件夹|链接|窗口|列表|进程|window|list|status", text,
                    re.I):
                continue
            return Intent(kind=rule.kind, confidence=rule.confidence, utterance=text,
                          slots=slots, source="rule", needs_plan=True)
        if extract_references(text):
            return Intent(kind=IntentKind.CHAT, confidence=0.6, utterance=text,
                          source="rule", needs_plan=False)
        return Intent(kind=IntentKind.CHAT, confidence=0.45, utterance=text,
                      source="default", needs_plan=False)


# ---------------------------------------------------------------------------
# Intent runtime
# ---------------------------------------------------------------------------


class IntentRuntime:
    def __init__(self, classifier: IntentClassifier | None = None,
                 resolver: ObjectResolver | None = None,
                 llm_classifier: Callable[[str, InteractionContext], dict | None] | None = None):
        self.classifier = classifier or IntentClassifier()
        self.resolver = resolver or ObjectResolver()
        self.llm_classifier = llm_classifier
        self.machine = InteractionStateMachine()

    def interpret(self, observation: Observation, context: InteractionContext) -> Intent:
        self.machine.transition(InteractionState.INTERPRETING, "interpret")
        intent = self.classifier.classify(observation.text)
        intent.object_refs = self.resolver.resolve(observation.text, context, observation.references)
        intent.raw["observation_id"] = observation.observation_id
        intent.raw["modalities"] = [m.value for m in observation.modalities]
        if intent.confidence < 0.6 and self.llm_classifier is not None:
            try:
                refined = self.llm_classifier(observation.text, context)
            except Exception:
                refined = None
            if isinstance(refined, dict) and refined.get("kind"):
                try:
                    intent.kind = IntentKind(str(refined["kind"]))
                    intent.confidence = max(intent.confidence, float(refined.get("confidence") or 0.6))
                    intent.slots.update(refined.get("slots") or {})
                    intent.source = "model"
                except ValueError:
                    pass
        return intent


def build_context(session_id: str, device_id: str, *, terminal: TerminalKind = TerminalKind.DESKTOP,
                  environment: dict | None = None, history: list[dict] | None = None,
                  active_app: str = "", active_window: str = "") -> InteractionContext:
    env = dict(environment or {})
    objects: list[ObjectReference] = []
    for window in env.get("windows", [])[:24]:
        if not isinstance(window, dict):
            continue
        objects.append(ObjectReference(
            kind="window", label=str(window.get("title") or ""),
            uri=str(window.get("id") or ""),
            attributes={"app_id": window.get("app_id", ""),
                        "focused": bool(window.get("is_focused") or window.get("focused"))},
        ))
    return InteractionContext(
        session_id=session_id, device_id=device_id, terminal=terminal,
        locale=str(env.get("locale") or "zh-CN"), timezone=str(env.get("timezone") or ""),
        active_app=active_app, active_window=active_window, objects=objects,
        environment=env, history=list(history or []),
    )
