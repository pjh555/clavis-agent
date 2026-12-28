"""L4 - Planner.

Converts an ``Intent`` into an ``ActionPlan``.  Simple, explicit commands get a
deterministic plan that can run without a model round-trip; ambiguous or
generative work becomes a cognitive plan executed by the model loop.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

from ..capability import TOOL_RISK
from ..desktop.targets import needs_tree
from ..protocol import (
    ActionPlan, ActionStep, Intent, IntentKind, InteractionContext, RiskLevel,
    new_id,
)


_DEICTIC_OPEN = re.compile(
    r"^\s*(?:打开|启动|运行|开一下|帮我开|open|launch|run)\s*"
    r"(?:它|这个|那个|当前应用|当前窗口|this|that|it)\s*$", re.I)


def _last_mentioned_app(context: InteractionContext) -> str:
    """Find the app the conversation was just about, not just the focused one."""
    env = context.environment or {}
    names: set[str] = set()
    for key in ("installed_apps",):
        for app in env.get(key) or []:
            if isinstance(app, dict) and app.get("name"):
                names.add(str(app["name"]))
    android = env.get("android") or {}
    if isinstance(android, dict):
        for app in android.get("apps") or []:
            if isinstance(app, dict) and app.get("name"):
                names.add(str(app["name"]))
    for message in reversed(context.history or []):
        content = str((message or {}).get("content") or "")
        if not content:
            continue
        hits = [(content.rfind(name), name) for name in names if name in content]
        if hits:
            return max(hits)[1]
    return ""


def _resolved_open_goal(intent: Intent, context: InteractionContext) -> str:
    """Resolve '打开它' to the app/window the user is actually referring to."""
    goal = str(intent.utterance or "").strip()
    if not _DEICTIC_OPEN.match(goal):
        return goal
    for candidate in (_last_mentioned_app(context),):
        label = str(candidate or "").strip()
        if label:
            return "打开 " + label
    for ref in intent.object_refs or []:
        label = str(getattr(ref, "label", "") or "").strip()
        if label:
            return "打开 " + label
    for candidate in (context.active_app, context.active_window):
        label = str(candidate or "").strip()
        if label:
            return "打开 " + label
    return goal


DIRECT_KINDS = {
    IntentKind.OPEN_APP,
    IntentKind.APP_TASK,
    IntentKind.OPEN_URL,
    IntentKind.CONTROL_WINDOW,
    IntentKind.INPUT_TEXT,
    IntentKind.CLIPBOARD,
    IntentKind.AUDIO_CONTROL,
    IntentKind.TRANSLATE,
    IntentKind.TRANSFER,
    IntentKind.CANCEL,
    IntentKind.CONFIRM,
}


# A launch verb followed by a second goal verb is a compound app task.  It
# must not be reduced to ``open_app``: "打开QQ音乐播放许嵩的歌" previously
# launched the first matching app and stopped before searching or playing.
_COMPOUND_APP_TASK = re.compile(
    r"(?:打开|启动|运行|开一下|帮我开|open|launch|run)\s*"
    r"(?P<app>[^\s，。；;,]{1,36}?)\s*"
    r"(?:并|然后|再|，|,|并且)?\s*"
    r"(?P<action>播放|听|搜索|搜一下|查找|发送|发消息|下单|购买|加入购物车|"
    r"点赞|关注|评论|收藏|选择|点开|切换到|查看|浏览|预约|报名|输入|说|"
                    r"发一句|发条|发个|发消息|发文字|告诉|"
    r"play|search|send|buy|find|watch|follow|like|comment)",
    re.I,
)
_RISKY_APP_ACTION = re.compile(
    r"支付|付款|下单|购买|转账|删除|发送|发一句|发条|发个|发消息|告诉|确认订单|清空|卸载|"
    r"\b(?:buy|pay|delete|send|transfer|purchase)\b", re.I)
_COMPOUND_IN_APP = re.compile(
    r"(?:在|用)\s*(?P<app>[^\s，。；;,]{1,36}?)\s*"
    r"(?:里|上|中|app|应用)?\s*"
    r"(?P<action>播放|听|搜索|搜|查找|发送|发消息|下单|购买|点赞|关注|评论|收藏|选择|点开|"
    r"play|search|send|buy|find)",
    re.I,
)


def _is_compound_app_task(utterance: str) -> bool:
    text = str(utterance or "").strip()
    if not text or re.search(r"https?://", text):
        return False
    return bool(_COMPOUND_APP_TASK.search(text) or _COMPOUND_IN_APP.search(text))


def _is_android_goal(utterance: str, context: InteractionContext) -> bool:
    """True when the compound goal names an Android/Droidloom app.

    The deterministic route must not hijack desktop-only apps: ``app_task``
    currently owns the Android accessibility backend, while desktop apps have
    their own semantic surfaces (WPS, browser, etc.).
    """
    text = str(utterance or "")
    if re.search(r"安卓|手机|平板|android|droidloom", text, re.I):
        return True
    android = context.environment.get("android") if isinstance(context.environment, Mapping) else None
    if isinstance(android, Mapping):
        for app in android.get("apps") or []:
            name = str(app.get("name") or "")
            package = str(app.get("package") or "")
            if name and name in text:
                return True
            if package and package in text:
                return True
    for ref in context.objects or []:
        if ref.kind != "app":
            continue
        if "droidloom" in str(ref.uri or "").lower() and (ref.label or "") in text:
            return True
    return False


@dataclass
class Planner:
    direct_confidence: float = 0.75
    allow_direct: bool = True

    def plan(self, intent: Intent, context: InteractionContext) -> ActionPlan:
        plan = ActionPlan(task_id=new_id("task"), goal=intent.utterance,
                          meta={"intent_id": intent.intent_id,
                                "intent_kind": intent.kind.value,
                                "terminal": context.terminal.value})
        if intent.kind in (IntentKind.CANCEL, IntentKind.CONFIRM):
            plan.direct = True
            return plan
        # A node operation needs an observation first. Never reduce it to a
        # keyboard action against whichever window happens to have focus.
        if needs_tree(intent.utterance):
            plan.direct = False
            return plan
        # Compound "open app + do something" goals are executed by the app
        # operator, which observes after each step and can continue searching,
        # tapping and verifying instead of stopping after launch.
        if intent.kind is IntentKind.OPEN_APP and _is_compound_app_task(intent.utterance):
            if _is_android_goal(intent.utterance, context):
                risky = bool(_RISKY_APP_ACTION.search(intent.utterance))
                plan.steps.append(ActionStep(
                    step_id=new_id("step"), capability="app_task",
                    arguments={"goal": _resolved_open_goal(intent, context),
                               "backend": "auto", "max_steps": 12,
                               "confirm": risky},
                    risk=RiskLevel.HIGH if risky else RiskLevel.MEDIUM,
                    requires_confirmation=risky,
                ))
                plan.direct = True
                return plan
            # Desktop compound goals need the model/tool loop (or a dedicated
            # app surface); never reduce them to a bad open_app name.
            plan.direct = False
            return plan
        if intent.kind not in DIRECT_KINDS or not self.allow_direct \
                or intent.confidence < self.direct_confidence:
            plan.direct = False
            return plan
        step = self._direct_step(intent, context)
        if step is None:
            plan.direct = False
            return plan
        plan.steps.append(step)
        plan.direct = True
        return plan

    def _direct_step(self, intent: Intent, context: InteractionContext) -> ActionStep | None:
        slots = intent.slots or {}
        refs = intent.object_refs or []
        if intent.kind is IntentKind.APP_TASK:
            if not _is_android_goal(intent.utterance, context):
                return None
            goal = _resolved_open_goal(intent, context)
            if not goal:
                return None
            if re.search(r"wps|word|文档|表格|幻灯片|office", goal, re.I):
                return None
            risky = bool(_RISKY_APP_ACTION.search(goal))
            return ActionStep(step_id=new_id("step"), capability="app_task",
                              arguments={"goal": goal, "backend": "auto", "max_steps": 12,
                                         "confirm": risky},
                              risk=RiskLevel.HIGH if risky else RiskLevel.MEDIUM,
                              requires_confirmation=risky)
        if intent.kind is IntentKind.OPEN_APP:
            name = str(slots.get("name") or "").casefold()
            if name and not _is_android_goal(intent.utterance, context):
                apps = [item for item in (context.environment or {}).get("installed_apps") or []
                        if isinstance(item, dict) and item.get("id")
                        and name in (str(item["id"]).casefold(), str(item.get("name") or "").casefold())]
                if len(apps) == 1:
                    return ActionStep(step_id=new_id("step"), capability="open_app",
                                      arguments={"app_id": apps[0]["id"]}, risk=RiskLevel.MEDIUM)
            goal = _resolved_open_goal(intent, context)
            if not goal:
                return None
            return ActionStep(step_id=new_id("step"), capability="app_task",
                              arguments={"goal": goal, "backend": "auto", "max_steps": 6},
                              risk=RiskLevel.LOW)
        if intent.kind is IntentKind.OPEN_URL:
            url = str(slots.get("url") or next((ref.uri for ref in refs if ref.kind == "url"), ""))
            if not url:
                return None
            return ActionStep(step_id=new_id("step"), capability="open_url",
                              arguments={"url": url}, risk=RiskLevel.LOW)
        if intent.kind is IntentKind.INPUT_TEXT:
            text = str(slots.get("text") or "").strip()
            if not text:
                return None
            return ActionStep(step_id=new_id("step"), capability="type_text",
                              arguments={"text": text}, risk=RiskLevel.MEDIUM)
        if intent.kind is IntentKind.CLIPBOARD:
            action = str(slots.get("action") or "read")
            if action == "read":
                return ActionStep(step_id=new_id("step"), capability="get_clipboard",
                                  arguments={}, risk=RiskLevel.LOW)
            text = str(slots.get("text") or "").strip()
            if not text:
                return None
            return ActionStep(step_id=new_id("step"), capability="set_clipboard",
                              arguments={"text": text}, risk=RiskLevel.MEDIUM)
        if intent.kind is IntentKind.AUDIO_CONTROL:
            percent = slots.get("percent")
            if slots.get("mute"):
                percent = 0
            if percent is None:
                return None
            return ActionStep(step_id=new_id("step"), capability="set_audio_volume",
                              arguments={"percent": max(0, min(150, int(percent)))},
                              risk=RiskLevel.MEDIUM)
        if intent.kind is IntentKind.TRANSLATE:
            target = str(slots.get("target_language") or "")
            text = str(slots.get("text") or "").strip()
            mode = str(slots.get("mode") or "text")
            if mode == "screen":
                return ActionStep(step_id=new_id("step"), capability="translate_screen",
                                  arguments={"geometry": "", "target_language": target},
                                  risk=RiskLevel.LOW)
            if not text:
                return None
            return ActionStep(step_id=new_id("step"), capability="translate_text",
                              arguments={"text": text, "target_language": target},
                              risk=RiskLevel.LOW)
        if intent.kind is IntentKind.TRANSFER:
            direction = str(slots.get("direction") or "send")
            path = str(slots.get("path") or "").strip()
            device = str(slots.get("device") or "").strip()
            if direction == "receive":
                return ActionStep(step_id=new_id("step"),
                                  capability="receive_files_from_phone",
                                  arguments={}, risk=RiskLevel.HIGH)
            if direction == "pull":
                if not path:
                    return None
                return ActionStep(step_id=new_id("step"), capability="pull_file_from_device",
                                  arguments={"remote_path": path, "device": device},
                                  risk=RiskLevel.HIGH)
            if not path:
                return None
            return ActionStep(step_id=new_id("step"), capability="send_file_to_device",
                              arguments={"path": path, "device": device},
                              risk=RiskLevel.HIGH)
        if intent.kind is IntentKind.CONTROL_WINDOW:
            action = str(slots.get("action") or "").lower()
            window = next((ref for ref in refs if ref.kind == "window"), None)
            window_id = window.uri if window else ""
            if not window_id:
                return None
            mapping = {
                "关闭": ("close_window", RiskLevel.MEDIUM),
                "close": ("close_window", RiskLevel.MEDIUM),
                "聚焦": ("focus_window", RiskLevel.LOW),
                "切换": ("focus_window", RiskLevel.LOW),
                "focus": ("focus_window", RiskLevel.LOW),
                "switch": ("focus_window", RiskLevel.LOW),
                "全屏": ("toggle_fullscreen", RiskLevel.LOW),
                "fullscreen": ("toggle_fullscreen", RiskLevel.LOW),
            }
            capability, risk = mapping.get(action, ("", RiskLevel.LOW))
            if not capability:
                return None
            return ActionStep(step_id=new_id("step"), capability=capability,
                              arguments={"id": int(window_id) if str(window_id).isdigit() else window_id},
                              risk=risk)
        return None
