"""Desktop application tasks. Read-only observations may repeat, inputs never retry."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Callable, Protocol
from urllib.parse import quote

from ..action_context import action_cancelled, current_action


class DesktopServices(Protocol):
    """Structural port supplied by the host, independent of its other backends."""

    execute_tool: Callable[..., dict]
    desktop_app_for: Callable[[str], dict | None]
    desktop_window_for: Callable[..., dict | None]
    desktop_focus_is_app: Callable[..., bool]
    desktop_message_flow: Callable[..., dict | None]
    desktop_observe: Callable[[dict], dict]
    desktop_goal_verified: Callable[..., bool]
    desktop_semantic_plan: Callable[..., dict]
    desktop_type_text: Callable[..., dict]
    desktop_click: Callable[..., dict]
    send_key: Callable[..., dict]


class _Stopped(Exception):
    """The next input would be unsafe or its outcome could not be verified."""


def _check_cancelled() -> None:
    if action_cancelled():
        raise _Stopped("任务已停止")


def _pause(seconds: float) -> None:
    if current_action.get() is None:
        time.sleep(seconds)
        return
    end = time.monotonic() + seconds
    while (remaining := end - time.monotonic()) > 0:
        _check_cancelled()
        time.sleep(min(remaining, 0.04))
    _check_cancelled()


def _select_target(services: DesktopServices, goal: str) -> tuple[str, dict | None]:
    match = re.search(r"在\s*(.{1,128}?)\s*(?:里面|中|里)(?=\s*(?:打开|搜索|查找|输入|点击|查看))", goal)
    if not match:
        match = re.search(r"(?:打开|启动|运行|\b(?:open|launch|run)\b)\s*(.+)", goal, re.I)
    wanted = match.group(1).strip() if match else ""
    app = services.desktop_app_for(goal)
    if app and wanted:
        # A shorter installed name can occur inside the requested name.
        # Never fall back to the catalog's partial name or command search.
        names = (str(app.get(key) or "") for key in ("name", "id"))
        boundary = (r"\s*(?=$|[，。,;；]|并|搜索|查找|输入|点击|查看|"
                    r"\b(?:and|search|find|type|click|show)\b)")
        if not any(name and re.match(re.escape(name) + boundary, wanted, re.I) for name in names):
            return wanted, None
    return wanted, app


def _execute_step(services: DesktopServices, config: dict, plan: dict, observation: dict) -> dict:
    """Dispatch exactly one planner action, using coordinates relative to the capture."""
    action = str(plan.get("action") or "").lower()
    if action == "key":
        key = str(plan.get("key") or "").strip()
        mods = plan.get("modifiers") or []
        if not key or not isinstance(mods, (tuple, list)):
            raise _Stopped("缺少有效的按键或修饰键")
        allowed = ("ctrl", "shift", "alt", "super", "meta")
        if any(str(m).lower() not in allowed for m in mods):
            raise _Stopped("无效的修饰键")
        return services.send_key(config, key, tuple(str(m).lower() for m in mods))
    if action == "type":
        text = plan.get("text")
        if not isinstance(text, str) or not text:
            raise _Stopped("缺少文本")
        return services.desktop_type_text(config, text)
    if action == "click":
        geometry = observation.get("geometry") or {}
        try:
            x, y = int(plan.get("x")), int(plan.get("y"))
            width, height = int(geometry.get("width") or 0), int(geometry.get("height") or 0)
            if (width and not 0 <= x < width) or (height and not 0 <= y < height):
                raise _Stopped("点击坐标超出目标窗口")
            x += int(geometry.get("x") or 0)
            y += int(geometry.get("y") or 0)
        except (AttributeError, TypeError, ValueError, OverflowError):
            raise _Stopped("缺少有效坐标") from None
        return services.desktop_click(config, x, y)
    if action == "wait":
        try:
            delay = max(0.2, min(10.0, float(plan.get("seconds") or 1.0)))
        except (TypeError, ValueError, OverflowError):
            delay = 1.0
        _pause(delay)
    elif action != "observe":
        raise _Stopped("不支持的桌面操作")
    return {"ok": True}


@dataclass
class _Task:
    services: DesktopServices
    config: dict
    goal: str
    app: dict | None
    wanted: str
    steps: list[dict] = field(default_factory=list)
    observation: dict = field(default_factory=dict)
    window_id: int | str | None = None

    def result(self, error: str = "") -> dict:
        reply = {"ok": not error, "backend": "desktop", "steps": self.steps,
                 "app": (self.app or {}).get("name") or self.wanted,
                 "observation": self.observation}
        if error:
            reply["error"] = error
        return reply

    def send(self, step: dict, callback: Callable, *args) -> None:
        _check_cancelled()
        try:
            result = callback(*args)
        except _Stopped as error:
            result = {"ok": False, "error": str(error)}
        except Exception:
            # Input may already have reached the application. Never replay it.
            result = None
        ok = isinstance(result, dict) and result.get("ok") is True
        error = (result.get("error") if isinstance(result, dict) else None) or "操作结果未知，已停止"
        self.steps.append({**step, "result": "ok" if ok else str(error)})
        if not ok:
            raise _Stopped(str(error))

    def check_focus(self) -> None:
        _check_cancelled()
        if self.app and self.services.desktop_focus_is_app(self.config, self.app) is not True:
            raise _Stopped("目标应用未获得焦点，已停止操作")

    def focus_target(self) -> None:
        if not self.app:
            if self.wanted:
                raise _Stopped("未找到目标应用")
            return
        window = self.services.desktop_window_for(self.config, self.app)
        if not window:
            self.send({"action": "launch", "app": self.app.get("name") or self.wanted},
                      self.services.execute_tool, "open_app", {"app_id": self.app.get("id")}, self.config)
            for _ in range(14):
                _pause(0.5)
                window = self.services.desktop_window_for(self.config, self.app)
                if window:
                    break
        if not window or window.get("id") is None:
            raise _Stopped("目标应用没有出现可聚焦的窗口")
        self.window_id = window["id"]
        self.send({"action": "focus", "window": self.window_id},
                  self.services.execute_tool, "focus_window", {"id": self.window_id}, self.config)
        _pause(0.4)
        self.check_focus()
        self.observation = {"window": {k: window.get(k) for k in ("id", "app_id", "title")}}

    def observe(self) -> None:
        _check_cancelled()
        observed = self.services.desktop_observe(self.config)
        if not isinstance(observed, dict) or observed.get("ok") is False:
            raise _Stopped("无法观察目标窗口")
        self.observation = observed
        current_id = (observed.get("window") or {}).get("id")
        if current_id is not None:
            if self.window_id is not None and str(current_id) != str(self.window_id):
                raise _Stopped("当前窗口已改变，已停止操作")
            self.window_id = current_id
        self.check_focus()

    def step(self, plan: dict) -> None:
        # A vision or language model may have taken seconds to respond.
        self.check_focus()
        self.send(plan, _execute_step, self.services, self.config, plan, self.observation)

    def verified(self) -> bool:
        self.check_focus()
        return self.services.desktop_goal_verified(self.config, self.app, self.goal, self.observation)

    def run_loop(self, max_steps: int, vision_plan: Callable, query: str) -> dict:
        self.observe()
        app_id = str((self.app or {}).get("id") or "").lower()
        search = query and any(t in app_id for t in ("chrome", "chromium", "firefox", "browser"))
        if search:
            self.step({"action": "key", "key": "l", "modifiers": ["ctrl"]})
            _pause(0.2)
            self.step({"action": "type", "text": "https://www.google.com/search?q=" + quote(query)})
            self.step({"action": "key", "key": "Return"})
            _pause(3.0)
            self.observe()
            if self.verified():
                return self.result()
        for _ in range(max(1, min(12, int(max_steps)))):
            plan = None
            if not str(self.observation.get("ocr_text") or "").strip():
                plan = vision_plan(self.config, self.goal, self.observation, self.steps)
            if plan is None:
                plan = self.services.desktop_semantic_plan(
                    self.config, self.goal, self.observation, self.steps)
            if not isinstance(plan, dict) or plan.get("ok") is False:
                error = plan.get("error") if isinstance(plan, dict) else ""
                raise _Stopped(str(error or "无法生成桌面操作计划"))
            if plan.get("done") is True or str(plan.get("action")).lower() == "done":
                self.check_focus()
                if search and not self.verified():
                    self.steps.append({**plan, "done": False, "reason": "尚未验证搜索目标"})
                    self.observe()
                    continue
                self.steps.append({**plan, "result": "goal verified by planner"})
                return self.result()
            self.step(plan)
            self.observe()
            if self.verified():
                return self.result()
        return self.result("已达到操作步数上限，未能验证目标")


def desktop_app_task(services: DesktopServices, config: dict, goal: str, *,
                     max_steps: int, confirm: bool, query: str, simple_open: bool,
                     vision_plan: Callable, delegate_task: Callable) -> dict:
    """Select a target, focus it, then run the existing app or planner flow."""
    url = re.search(r"https?://[^\s，。；;]+", goal, re.I)
    if url and any(word in goal.casefold() for word in ("打开", "访问", "浏览", "open", "browse", "visit")):
        task = _Task(services, config, goal, None, "")
        try:
            task.send({"action": "open_url", "url": url.group()},
                      services.execute_tool, "open_url", {"url": url.group()}, config)
        except _Stopped as error:
            return task.result(str(error))
        return task.result()
    cc = config.get("computer_control") or {}
    if not all(cc.get(flag, True) for flag in ("enabled", "allow_windows", "allow_input")):
        return {"ok": False, "error": "桌面操作未启用"}
    wanted, app = _select_target(services, goal)
    if app and str(app.get("id") or "").startswith("droidloom-"):
        if not cc.get("allow_android", True):
            return {"ok": False, "error": "Android 操作未启用"}
        return delegate_task(config, goal, max_steps=max_steps, confirm=confirm)
    task = _Task(services, config, goal, app, wanted)
    try:
        task.focus_target()
        if app:
            if simple_open:
                return task.result()
            message = services.desktop_message_flow(config, app, goal, confirm=confirm)
            if message is not None:
                return message
        return task.run_loop(max_steps, vision_plan, query)
    except _Stopped as error:
        return task.result(str(error))
