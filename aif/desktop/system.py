"""Permission-checked desktop tools. All I/O comes from the injected services."""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from ..action_context import action_cancelled
from ..platform.linux import parse_windows, volume_command
from ..tool_schema import validate_tool_arguments
from .protocol import failure
from .tools import ACTION, DESKTOP_TOOLS, TREE, denied_permission

if TYPE_CHECKING:
    from ..platform_tools import ToolServices


_DENIED = {
    "allow_windows": "窗口操作未启用",
    "allow_input": "输入控制未启用",
    "allow_clipboard": "剪贴板操作未启用",
    "allow_audio": "音频设备操作未启用",
    "allow_launch": "启动应用未启用",
}


def _action(services: ToolServices, name: str, config: dict, value: str | int,
            command: list[str], **options) -> dict:
    # Only a missing adapter may fall back. A failed action may already
    # have delivered input, launched a process or changed application state.
    if action_cancelled():
        return services.error("任务已停止")
    result = services.platform_call(name, value)
    if result is not None:
        return result
    return services.run_command(command, config, **options)


def _integer(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _installed(services: ToolServices, name, config, args) -> dict:
    limit = _integer(args.get("limit")) or 60
    query = str(args.get("query") or "").strip()
    return {"ok": True, "output": services.search_installed_apps(query, max(1, min(120, limit)))}


def _open_app(services: ToolServices, name, config, args) -> dict:
    target = args.get("app_id")
    if set(args) != {"app_id"} or not isinstance(target, str) or not target.strip():
        return services.error("只接受已安装应用的 app_id 或完整名称")
    target = target.strip()
    apps = services.search_installed_apps(target, 120)
    exact = [app for app in apps if app.get("id") == target]
    matches = exact or [app for app in apps if app.get("name") == target]
    if len(matches) != 1:
        return services.error("未找到唯一匹配的应用，请先调用 list_installed_apps 并指定应用 id")
    desktop_id = matches[0].get("id")
    if (not isinstance(desktop_id, str) or not desktop_id or desktop_id.startswith("-")
            or "/" in desktop_id or "\x00" in desktop_id):
        return services.error("无效的应用 id")
    return _action(services, name, config, desktop_id, ["gtk-launch", desktop_id])


def _open_url(services: ToolServices, name, config, args) -> dict:
    url = str(args.get("url") or "").strip()
    try:
        parsed = urlsplit(url)
        valid = parsed.scheme in ("http", "https") and parsed.hostname
    except ValueError:
        valid = False
    if not valid or re.search(r"[\s\x00]", url):
        return services.error("只允许打开 http(s) URL")
    return _action(services, name, config, url, ["xdg-open", url])


def _windows(services: ToolServices, name, config, args) -> dict:
    result = services.platform_call(name)
    if result is not None:
        return result
    result = services.niri_json(["windows"], config)
    if not result.get("ok"):
        return result
    try:
        windows = parse_windows(result.get("output"))
    except (TypeError, ValueError) as exc:
        return services.error(f"无法解析 niri 窗口列表：{exc}")
    return {"ok": True, "output": [window.as_dict() for window in windows]}


def _monitors(services: ToolServices, name, config, args) -> dict:
    result = services.niri_json(["outputs"], config)
    if not result.get("ok"):
        return result
    try:
        outputs = json.loads(result.get("output"))
        if not isinstance(outputs, dict) or not all(isinstance(v, dict) for v in outputs.values()):
            return services.error("无效的 niri 显示器列表")
        focused = None
        if outputs and not any("is_focused" in item for item in outputs.values()):
            focus = services.niri_json(["focused-output"], config)
            if not focus.get("ok"):
                return focus
            current = json.loads(focus.get("output"))
            focused = current.get("name") if isinstance(current, dict) else None
    except (TypeError, ValueError) as exc:
        return services.error(f"无法解析 niri 显示器信息：{exc}")
    monitors = []
    for key, output in outputs.items():
        mode = output.get("current_mode")
        modes = output.get("modes")
        if isinstance(mode, int) and isinstance(modes, list) and 0 <= mode < len(modes):
            mode = modes[mode]
        size = output.get("logical") or mode
        size = size if isinstance(size, dict) else {}
        monitors.append({"name": key, "focused": bool(output.get("is_focused", key == focused)),
                         "width": size.get("width"), "height": size.get("height")})
    return {"ok": True, "output": monitors}


def _monitor_action(services: ToolServices, name, config, args) -> dict:
    monitor = str(args.get("name") or "").strip()
    direction = str(args.get("direction") or "").strip().lower()
    action = name.replace("_", "-")
    if monitor and not monitor.startswith("-"):
        return services.niri_action([action, monitor], config)
    if not monitor and direction in ("left", "right", "up", "down", "next", "previous"):
        return services.niri_action([action + "-" + direction], config)
    return services.error("需要 monitor 名称或方向")


def _locate(services: ToolServices, args: dict):
    query = str(args.get("query") or args.get("title") or "").strip()
    if query and services.grounding is not None:
        scene = services.grounding.observe("desktop")
        return services.grounding.locate(scene, query)
    return None


def _window_action(services: ToolServices, name, config, args) -> dict:
    window_id = _integer(args.get("id"))
    if name == "focus_window" and args.get("id") is None:
        element = _locate(services, args)
        if element is not None:
            window_id = _integer((element.state or {}).get("window_id"))
    if window_id is None or not 0 < window_id < 2**64:
        return services.error("缺少有效的窗口 id 或可匹配的窗口标题")
    if name != "toggle_fullscreen":
        result = services.platform_call(name, str(window_id))
        if result is not None:
            return result
    action = "fullscreen-window" if name == "toggle_fullscreen" else name.replace("_", "-")
    return services.niri_action([action, "--id", str(window_id)], config)


def _pointer(services: ToolServices, name, config, args) -> dict:
    button = str(args.get("button", "left")).lower()
    code = {"left": "0xC0", "right": "0xC1", "middle": "0xC2"}.get(button)
    if name == "desktop_click" and code is None:
        return services.error("无效的鼠标按键")
    x, y = _integer(args.get("x")), _integer(args.get("y"))
    if "x" not in args and "y" not in args:
        element = _locate(services, args)
        if element is not None and element.center and element.center != (0, 0):
            x, y = map(_integer, element.center)
    if x is None or y is None:
        return services.error("缺少有效的屏幕坐标或可定位的桌面控件")
    if action_cancelled():
        return services.error("任务已停止")
    moved = services.run_command(["ydotool", "mousemove", "--absolute", str(x), str(y)], config)
    if not moved.get("ok"):
        return services.error("无法移动指针，请检查 ydotoold：" + str(moved.get("error") or ""))
    if name == "desktop_move":
        return moved
    if action_cancelled():
        return services.error("任务已停止，未执行点击")
    return services.run_command(["ydotool", "click", code], config)


def _key(services: ToolServices, name, config, args) -> dict:
    keys = args.get("keys") if name == "key_combo" else [args.get("key")]
    if not isinstance(keys, list) or not keys:
        return services.error("keys 必须是键名数组")
    modifiers = []
    normal = []
    for key in keys:
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_+\-]+", key.strip()):
            return services.error("无效的按键名称")
        key = key.strip()
        mod = key.lower()
        if name == "key_combo" and mod in ("ctrl", "shift", "alt", "super", "meta", "logo", "altgr"):
            modifiers.append("logo" if mod in ("super", "meta") else mod)
        else:
            normal.append(key)
    if len(normal) != 1:
        return services.error("快捷键需要且只能有一个普通键")
    key = normal[0]
    if name == "press_key":
        return _action(services, name, config, key, ["wtype", "-k", key])
    command = ["wtype"]
    for mod in modifiers:
        command.extend(["-M", mod])
    command.extend(["-k", key])
    for mod in reversed(modifiers):
        command.extend(["-m", mod])
    return services.run_command(command, config)


def _text(services: ToolServices, name, config, args) -> dict:
    text = args.get("text")
    if not isinstance(text, str) or "\x00" in text or (name == "type_text" and not text):
        return services.error("缺少有效的文本")
    command = ["wtype", "-"] if name == "type_text" else ["wl-copy"]
    return _action(services, name, config, text, command, input_text=text)


def _clipboard(services: ToolServices, name, config, args) -> dict:
    result = services.platform_call(name)
    if result is None:
        result = services.run_command(["wl-paste", "--no-newline", "--type", "text"], config)
    if result.get("ok") and not str(result.get("output") or "").strip():
        return {**result, "output": "（剪贴板为空）"}
    return result


def _focused_text(services: ToolServices, name, config, args) -> dict:
    window_id = _integer(args.get("window_id"))
    if args.get("window_id") is not None:
        if window_id is None or window_id <= 0:
            return services.error("缺少有效的窗口 id")
    limit = _integer(args.get("max_chars")) or 24000
    return services.read_focused_text(config, window_id, max(1000, min(120000, limit)))


def _devices(services: ToolServices, name, config, args) -> dict:
    devices = services.audio_devices()
    if devices.get("error"):
        return services.error(str(devices["error"]))
    if name == "list_audio_devices":
        return {"ok": True, "output": devices}
    sink = str(args.get("name") or "").strip()
    if not sink or not any(item.get("name") == sink for item in devices.get("sinks", [])):
        return services.error("未知音频输出设备，请先调用 list_audio_devices")
    return services.run_command(["pactl", "set-default-sink", sink], config)


def _volume(services: ToolServices, name, config, args) -> dict:
    percent = _integer(args.get("percent"))
    if percent is None:
        return services.error("缺少有效的音量百分比")
    percent = max(0, min(150, percent))
    return _action(services, name, config, percent, volume_command(percent))


_HANDLERS = {
    "list_installed_apps": _installed,
    "open_app": _open_app,
    "open_url": _open_url,
    "list_windows": _windows,
    "list_monitors": _monitors,
    "focus_monitor": _monitor_action,
    "move_window_to_monitor": _monitor_action,
    "focus_window": _window_action,
    "close_window": _window_action,
    "toggle_fullscreen": _window_action,
    "desktop_click": _pointer,
    "desktop_move": _pointer,
    "press_key": _key,
    "key_combo": _key,
    "type_text": _text,
    "set_clipboard": _text,
    "get_clipboard": _clipboard,
    "read_focused_app_text": _focused_text,
    "list_audio_devices": _devices,
    "set_default_audio_device": _devices,
    "set_audio_volume": _volume,
}


def _dispatch(services: ToolServices, name: str, config: dict, arguments: dict,
              session_id: str, cc: dict) -> dict:
    denied = denied_permission(name, cc, arguments)
    if name in (TREE, ACTION):
        if denied:
            return failure("forbidden", "Desktop observation or input disabled.")
        errors = validate_tool_arguments(DESKTOP_TOOLS[name].parameters(), arguments)
        if errors:
            return failure("invalid_request", errors[0])
        if services.desktop is None:
            return failure("unavailable", "No desktop service is attached.")
        handle = services.desktop.observe if name == TREE else services.desktop.act
        return handle(session_id, **arguments)
    if denied:
        return services.error(_DENIED[denied])
    return _HANDLERS[name](services, name, config, arguments)


SYSTEM_TOOLS = dict.fromkeys((*_HANDLERS, TREE, ACTION), _dispatch)
