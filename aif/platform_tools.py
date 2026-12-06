"""Platform tool port: dispatcher and handlers extracted from the daemon.

The daemon supplies every platform action through :class:`ToolServices`; this
module never imports the daemon or reaches for process-global state.  Keeping
the mapping here (rather than a growing if/elif chain in the composition
script) is the first step of the daemon split.
"""
from __future__ import annotations

import contextvars
import json
import os
import re
import shlex
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from .action_context import current_action

_TOOL_STREAM: contextvars.ContextVar[Callable[[str], None] | None] = (
    contextvars.ContextVar("clavis_tool_stream", default=None))


def set_tool_stream(callback: Callable[[str], None] | None):
    return _TOOL_STREAM.set(callback)


def reset_tool_stream(token) -> None:
    try:
        _TOOL_STREAM.reset(token)
    except (ValueError, LookupError):
        pass


def stream_sink_active() -> bool:
    return _TOOL_STREAM.get() is not None


def emit_tool_output(text: str) -> None:
    callback = _TOOL_STREAM.get()
    if callback is not None:
        try:
            callback(str(text))
        except Exception:
            pass


@dataclass(frozen=True)
class ToolServices:
    error: Callable[[str], dict]
    computer_config: Callable[[dict], dict]
    platform_call: Callable[..., dict | None]
    niri_json: Callable[..., dict]
    niri_action: Callable[..., dict]
    run_command: Callable[..., dict]
    read_focused_text: Callable[..., dict]
    search_installed_apps: Callable[..., list[dict]]
    web_search: Callable[..., list[dict]]
    read_url: Callable[..., tuple[str, str, int]]
    create_document: Callable[[dict, dict], dict]
    discover_skills: Callable[[dict], list[dict]]
    parse_skill_markdown: Callable[[Path], tuple[dict, str]]
    skill_resources: Callable[[Path], list[str]]
    manage_mcp: Callable[[dict], dict]
    manage_skill: Callable[[dict], dict]
    mcp_config: Callable[[dict], dict]
    mcp_allowed: Callable[[str, dict], bool]
    mcp_call: Callable[..., dict]
    parse_arguments: Callable[[Any], dict]
    session_attachments: Callable[[str], set[str]]
    android_ui_nodes: Callable[..., tuple[dict | None, dict]]
    android_tap_node: Callable[..., dict]
    android_find_node: Callable[..., dict | None]
    android_screenshot: Callable[..., dict]
    android_semantic: Callable[..., dict]
    adb: Callable[..., dict]
    android_apps: Callable[[], list[dict]]
    android_keycodes: Mapping[str, int]
    audio_devices: Callable[[], dict]
    image_analyzer: Callable[[], Any]
    screen_capture: Callable[[], Any]
    section_enabled: Callable[[dict, str], bool]
    translation_service: Callable[[], Any]
    app_task: Callable[..., dict]
    document_annotator: Callable[[], Any]
    hide_annotations: Callable[[], None]
    publish_annotation: Callable[[dict], dict]
    transfer_manager: Callable[[], Any]
    office_collaboration: Callable[[], Any]
    office_image_editor: Callable[[], Any]
    attachment_path: Callable[[str], Path]
    deepseek_ocr: Callable[..., tuple[str, int]]
    deepseek_ready: Callable[[dict], bool]
    extract_document_text: Callable[..., str | None]
    state_dir: Path
    cloud_document_suffixes: set[str]
    document_suffixes: set[str]
    grounding: Any = None
    stream_command: Callable[..., dict] | None = None
    delegate_subagents: Callable[..., dict] | None = None


def parse_tool_arguments(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def _tool_error(message: str) -> dict:
    return {"ok": False, "error": message}


tool_error = _tool_error

def _tool_load_skill(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    skills = services.discover_skills(config)
    wanted = str(arguments.get("name") or "").strip()
    entry = next((item for item in skills if item["name"] == wanted), None)
    if entry is None:
        return _tool_error("没有这个技能：" + wanted)
    if not entry["enabled"]:
        return _tool_error("该技能已被用户停用")
    meta, body = services.parse_skill_markdown(Path(entry["dir"]) / "SKILL.md")
    resource = str(arguments.get("resource") or "").strip()
    if resource:
        base = Path(entry["dir"]).resolve()
        target = (base / resource).resolve()
        if not str(target).startswith(str(base) + os.sep):
            return _tool_error("非法的资源路径")
        if not target.is_file():
            return _tool_error("技能目录里没有这个文件：" + resource)
        text = target.read_text(encoding="utf-8", errors="replace")[:200_000]
        return {"ok": True, "output": {"name": wanted, "resource": resource, "text": text}}
    return {"ok": True, "output": {"name": wanted, "dir": entry["dir"],
                                   "resources": services.skill_resources(Path(entry["dir"])),
                                   "instructions": body[:50_000]}}

def _tool_manage_mcp(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not services.computer_config(config).get("allow_config", True):
        return _tool_error("对话修改 MCP/技能配置已在 Agent 设置中关闭")
    return services.manage_mcp(arguments) if name == "manage_mcp" else services.manage_skill(arguments)

def _tool_ocr_image(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not services.deepseek_ready(config):
        return _tool_error("OCR 服务不可用：当前供应商不是 DeepSeek 或未配置 API Key")
    raw = str(arguments.get("path") or "").strip()
    if not raw:
        return _tool_error("缺少图片路径")
    resolved = str(services.attachment_path(raw).resolve())
    allowed = services.session_attachments(session_id)
    state_root = str(services.state_dir.resolve())
    if resolved not in allowed and not resolved.startswith(state_root + os.sep):
        return _tool_error("该路径不在本次会话的附件列表中")
    path = Path(resolved)
    if not path.is_file():
        return _tool_error("文件不存在")
    purpose = str(arguments.get("purpose") or "text_recognition").strip().lower()
    if purpose not in ("text_recognition", "rich_layout_recognition"):
        purpose = "text_recognition"
    emit_tool_output(f"OCR: {path.name}")
    try:
        text, pages = services.deepseek_ocr(config, path, purpose)
    except Exception as error:
        return _tool_error(f"OCR 识别失败：{error}")
    if not text.strip():
        return _tool_error("OCR 没有识别出文字")
    emit_tool_output(f"OCR 完成: {len(text)} 字符")
    return {"ok": True, "output": {"path": resolved, "pages": pages,
                                   "purpose": purpose, "text": text}}

def _tool_read_attachment(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    raw = str(arguments.get("path") or "").strip()
    if not raw:
        return _tool_error("缺少附件路径")
    resolved = str(services.attachment_path(raw).resolve())
    allowed = services.session_attachments(session_id)
    if resolved not in allowed:
        return _tool_error("该路径不在本次会话的附件列表中")
    emit_tool_output(f"读取附件: {Path(resolved).name}")
    try:
        data = Path(resolved).read_bytes()
    except OSError as error:
        return _tool_error(str(error))
    suffix = Path(resolved).suffix.lower()
    if suffix in services.document_suffixes or suffix in services.cloud_document_suffixes:
        extracted = services.extract_document_text(Path(resolved), 200_000)
        if extracted and extracted.strip():
            return {"ok": True, "output": {"path": resolved, "bytes": len(data),
                                           "truncated": len(extracted) >= 200_000,
                                           "text": extracted}}
        # No text layer: this is usually a scanned document, so let the
        # OCR service read it instead of failing the tool call.
        if services.deepseek_ready(config):
            try:
                text, pages = services.deepseek_ocr(config, Path(resolved), "text_recognition")
            except Exception as error:
                return _tool_error(f"该 PDF/Office 文档没有文本层，OCR 识别失败：{error}")
            if text.strip():
                return {"ok": True, "output": {"path": resolved, "bytes": len(data),
                                               "truncated": len(text) >= 200_000,
                                               "pages": pages, "source": "ocr",
                                               "text": text[:200_000]}}
        return _tool_error("该 PDF/Office 文档没有可抽取的文本（可能是扫描件）")
    truncated = len(data) > 200_000
    if truncated:
        data = data[:200_000]
    if b"\x00" in data[:4096]:
        return _tool_error("该附件是二进制文件，无法作为文本读取")
    return {"ok": True, "output": {"path": resolved, "bytes": len(data),
                                   "truncated": truncated,
                                   "text": data.decode("utf-8", "replace")}}

def _tool_list_installed_apps(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    query = str(arguments.get("query") or "").strip()
    try:
        limit = int(arguments.get("limit") or 60)
    except (TypeError, ValueError):
        limit = 60
    apps = services.search_installed_apps(query, limit)
    return {"ok": True, "output": apps}

def _tool_app_task(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_android", True):
        return _tool_error("应用操作未启用")
    goal = str(arguments.get("goal") or "").strip()
    if not goal:
        return _tool_error("缺少应用操作目标")
    try:
        max_steps = int(arguments.get("max_steps") or 8)
    except (TypeError, ValueError):
        max_steps = 8
    return services.app_task(config, goal, backend=str(arguments.get("backend") or "auto"),
                     max_steps=max_steps, confirm=arguments.get("confirm") is True)

def _tool_android_semantic(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_android", True):
        return _tool_error("Android 操作未启用")
    goal = str(arguments.get("goal") or "").strip()
    if not goal:
        return _tool_error("缺少 Android 操作目标")
    return services.android_semantic(config, goal, confirm=arguments.get("confirm") is True)

def _tool_android_list_apps(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_android", True):
        return _tool_error("Android 操作未启用")
    query = str(arguments.get("query") or "").strip().casefold()
    apps = services.android_apps()
    if query:
        apps = [app for app in apps if query in app["name"].casefold()
                or query in app["package"].casefold()]
    return {"ok": True, "output": apps}

def _tool_android_current_activity(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_android", True):
        return _tool_error("Android 操作未启用")
    bridged = services.platform_call("android_current_activity")
    if bridged is not None and bridged.get("output") not in ("", "unknown"):
        return bridged
    result = services.adb(config, ["shell", "dumpsys", "activity", "activities"])
    if not result.get("ok"):
        return result
    for line in (result.get("output") or "").splitlines():
        if "topResumedActivity" in line or "mResumedActivity" in line:
            return {"ok": True, "output": line.strip()}
    return {"ok": True, "output": "unknown"}

def _tool_android_ui_dump(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_android", True):
        return _tool_error("Android 操作未启用")
    data, result = services.android_ui_nodes(config)
    if not data:
        return result
    return {"ok": True, "output": data}

def _tool_android_screenshot(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_android", True):
        return _tool_error("Android 操作未启用")
    return services.android_screenshot(config)

def _tool_android_tap(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_android", True):
        return _tool_error("Android 操作未启用")
    try:
        x = int(arguments.get("x"))
        y = int(arguments.get("y"))
    except (TypeError, ValueError):
        return _tool_error("缺少有效的 Android 坐标")
    bridged = services.platform_call("android_tap", x, y)
    if bridged is not None:
        return bridged
    return services.adb(config, ["shell", "input", "tap", str(x), str(y)])

def _tool_android_find_and_tap(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_android", True):
        return _tool_error("Android 操作未启用")
    query = str(arguments.get("query") or "").strip()
    if not query:
        return _tool_error("缺少要查找的文本")
    data, result = services.android_ui_nodes(config)
    if not data:
        return result
    node = services.android_find_node(data.get("nodes", []), query)
    if not node:
        visible = [item.get("text") or item.get("description") for item in data.get("nodes", [])
                   if item.get("text") or item.get("description")]
        return _tool_error("没有找到 Android UI 节点：" + query + "；当前可见文本：" + " | ".join(visible[:20]))
    tap_result = services.android_tap_node(config, node)
    tap_result["node"] = node
    return tap_result

def _tool_android_swipe(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_android", True):
        return _tool_error("Android 操作未启用")
    try:
        x1, y1 = int(arguments.get("x1")), int(arguments.get("y1"))
        x2, y2 = int(arguments.get("x2")), int(arguments.get("y2"))
    except (TypeError, ValueError):
        return _tool_error("缺少有效的 Android 滑动坐标")
    duration = max(50, min(3000, int(arguments.get("duration_ms") or 300)))
    bridged = services.platform_call("android_swipe", x1, y1, x2, y2, duration)
    if bridged is not None:
        return bridged
    return services.adb(config, ["shell", "input", "swipe", str(x1), str(y1), str(x2), str(y2), str(duration)])

def _tool_android_keyevent(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_android", True):
        return _tool_error("Android 操作未启用")
    key = str(arguments.get("key") or "").strip().lower().removeprefix("keycode_")
    code = services.android_keycodes.get(key)
    if code is None:
        if not key.isdigit():
            return _tool_error("未知 Android keyevent：" + key)
        code = int(key)
    return services.adb(config, ["shell", "input", "keyevent", str(code)])

def _tool_android_input_text(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_android", True):
        return _tool_error("Android 操作未启用")
    text = str(arguments.get("text") or "")
    if not text:
        return _tool_error("没有要输入的文本")
    # `input text` is ASCII/keyboard-map based. Keep the encoded form for
    # ADB; non-ASCII is reported clearly instead of silently typing wrong
    # characters.
    if any(ord(char) > 127 for char in text):
        # ADB `input text` is keyboard-map based and drops CJK. If the
        # Droidloom window is focused, try the host Wayland input method
        # as a fallback; otherwise report the limitation explicitly.
        fallback = services.run_command(["wtype", "--", text], config)
        if fallback.get("ok"):
            return {"ok": True, "output": "typed through host Wayland input method"}
        return _tool_error("Android input text 仅支持 ASCII；中文请输入到宿主输入法或使用应用内粘贴")
    encoded = text.replace(" ", "%s")
    return services.adb(config, ["shell", "input", "text", shlex.quote(encoded)])

def _tool_list_audio_devices(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_audio", True):
        return _tool_error("音频设备操作未启用")
    return {"ok": True, "output": services.audio_devices()}

def _tool_set_default_audio_device(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_audio", True):
        return _tool_error("音频设备操作未启用")
    sink = str(arguments.get("name") or "").strip()
    available = {item["name"] for item in services.audio_devices().get("sinks", [])}
    if sink not in available:
        return _tool_error("未知音频输出设备；请先调用 list_audio_devices")
    return services.run_command(["pactl", "set-default-sink", sink], config)

def _tool_set_audio_volume(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_audio", True):
        return _tool_error("音频设备操作未启用")
    try:
        percent = int(arguments.get("percent"))
    except (TypeError, ValueError):
        return _tool_error("缺少有效的音量百分比")
    percent = max(0, min(150, percent))
    bridged = services.platform_call("set_audio_volume", percent)
    if bridged is not None:
        return bridged
    return services.run_command(["pactl", "set-sink-volume", "@DEFAULT_AUDIO_SINK@", f"{percent}%"], config)

def _tool_capture_screen(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if cc.get("allow_translate", True) is False or not services.section_enabled(config, "translation"):
        return _tool_error("屏幕翻译未启用")
    if name == "translate_text":
        text = str(arguments.get("text") or "").strip()
        if not text:
            return _tool_error("缺少要翻译的文本")
        try:
            result = services.translation_service().translate_text(
                text, target=str(arguments.get("target_language") or ""),
                source=str(arguments.get("source_language") or ""),
                style=str(arguments.get("style") or "natural"))
        except Exception as error:
            return _tool_error(f"翻译失败：{error}")
        return {"ok": True, "output": result}
    geometry = str(arguments.get("geometry") or "").strip()
    emit_tool_output("截屏中")
    capture = services.screen_capture().capture(geometry,
                                        screen=str(arguments.get("screen") or ""),
                                        label="translate" if name == "translate_screen"
                                        else "capture")
    if not capture.get("ok"):
        return _tool_error(str(capture.get("error") or "截图失败"))
    if name == "capture_screen":
        emit_tool_output("截屏完成")
        return {"ok": True, "output": capture}
    try:
        result = services.translation_service().translate_image(
            capture["path"], target=str(arguments.get("target_language") or ""),
            source=str(arguments.get("source_language") or ""))
    except Exception as error:
        return _tool_error(f"屏幕翻译失败：{error}")
    result["capture"] = capture
    result["path"] = capture["path"]
    return {"ok": True, "output": result}

def _tool_analyze_image(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if cc.get("allow_translate", True) is False:
        return _tool_error("图片分析未启用")
    path = str(arguments.get("path") or "").strip()
    if not path:
        return _tool_error("缺少图片路径")
    emit_tool_output("图片分析中")
    result = services.image_analyzer().analyze(path, prompt=str(arguments.get("prompt") or ""))
    if result.get("ok"):
        emit_tool_output("图片分析完成")
        return result
    return _tool_error(str(result.get("error") or "图片分析失败"))

def _tool_annotate_document(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if cc.get("allow_windows", True) is False:
        return _tool_error("文档标注需要窗口/屏幕访问权限")
    services.hide_annotations()
    result = services.publish_annotation(
        services.document_annotator().annotate(str(arguments.get("goal") or "")))
    if not result.get("ok"):
        return _tool_error(str(result.get("error") or "圈注失败"))
    return {"ok": True, "output": result}

def _tool_list_transfer_devices(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if cc.get("allow_transfer", True) is False or not services.section_enabled(config, "transfer"):
        return _tool_error("互传未启用")
    manager = services.transfer_manager()
    if name == "list_transfer_devices":
        return {"ok": True, "output": manager.list_devices()}
    if name == "send_file_to_device":
        path = str(arguments.get("path") or "").strip()
        if not path:
            return _tool_error("缺少要发送的文件路径")
        result = manager.send(path, device=str(arguments.get("device") or ""),
                              remote_dir=str(arguments.get("remote_dir") or ""))
        return result if result.get("ok") else _tool_error(
            str(result.get("error") or "发送失败"))
    if name == "pull_file_from_device":
        remote = str(arguments.get("remote_path") or "").strip()
        if not remote:
            return _tool_error("缺少手机文件路径")
        result = manager.pull(remote, device=str(arguments.get("device") or ""),
                              local_dir=str(arguments.get("local_dir") or ""))
        return result if result.get("ok") else _tool_error(
            str(result.get("error") or "接收失败"))
    try:
        port = int(arguments.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    result = manager.receive_mishare(phone_ip=str(arguments.get("phone_ip") or ""),
                                     port=port)
    return result if result.get("ok") else _tool_error(
        str(result.get("error") or "无法启动接收"))

def _tool_list_windows(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_windows", True):
        return _tool_error("窗口操作未启用")
    bridged = services.platform_call("list_windows")
    if bridged is not None:
        return bridged
    result = services.niri_json(["windows"], config)
    if not result.get("ok"):
        return result
    try:
        windows = json.loads(result.get("output") or "[]")
        simplified = [{"id": w.get("id"), "title": w.get("title", ""), "app_id": w.get("app_id", ""),
                       "focused": w.get("is_focused", False), "workspace_id": w.get("workspace_id")}
                      for w in windows if isinstance(w, dict)]
        return {"ok": True, "output": simplified}
    except ValueError:
        return {"ok": True, "output": result.get("output", "")}

def _tool_list_monitors(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_windows", True):
        return _tool_error("窗口操作未启用")
    result = services.niri_json(["outputs"], config)
    if not result.get("ok"):
        return result
    try:
        outputs = json.loads(result.get("output") or "{}")
        monitors = [{"name": key,
                     "focused": bool(value.get("is_focused")),
                     "width": ((value.get("logical") or {}).get("width")
                               or (value.get("current_mode") or {}).get("width")),
                     "height": ((value.get("logical") or {}).get("height")
                                or (value.get("current_mode") or {}).get("height"))}
                    for key, value in outputs.items() if isinstance(value, dict)]
        return {"ok": True, "output": monitors}
    except ValueError:
        return {"ok": True, "output": result.get("output", "")}

def _tool_focus_monitor(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_windows", True):
        return _tool_error("窗口操作未启用")
    monitor = str(arguments.get("name") or "").strip()
    direction = str(arguments.get("direction") or "").strip().lower()
    action = "focus-monitor" if name == "focus_monitor" else "move-window-to-monitor"
    if monitor:
        return services.niri_action([action, monitor], config)
    if direction in ("left", "right", "up", "down", "next", "previous"):
        return services.niri_action([action + "-" + direction], config)
    return _tool_error("需要 monitor 名称或方向")

def _tool_focus_window(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_windows", True):
        return _tool_error("窗口操作未启用")
    window_id = None
    try:
        window_id = int(arguments.get("id"))
    except (TypeError, ValueError):
        query = str(arguments.get("title") or arguments.get("query") or "").strip()
        if query and services.grounding is not None:
            scene = services.grounding.observe("desktop")
            found = services.grounding.locate(scene, query)
            if found is not None:
                window_id = int((found.state or {}).get("window_id") or 0) or None
    if not window_id:
        return _tool_error("缺少有效的窗口 id 或可匹配的窗口标题")
    bridged = services.platform_call("focus_window", str(window_id))
    if bridged is not None:
        return bridged
    return services.niri_action(["focus-window", "--id", str(window_id)], config)

def _tool_close_window(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_windows", True):
        return _tool_error("窗口操作未启用")
    try:
        window_id = int(arguments.get("id"))
    except (TypeError, ValueError):
        return _tool_error("缺少有效的窗口 id")
    bridged = services.platform_call("close_window", str(window_id))
    if bridged is not None:
        return bridged
    return services.niri_action(["close-window", "--id", str(window_id)], config)

def _tool_toggle_fullscreen(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_windows", True):
        return _tool_error("窗口操作未启用")
    try:
        window_id = int(arguments.get("id"))
    except (TypeError, ValueError):
        return _tool_error("缺少有效的窗口 id")
    return services.niri_action(["fullscreen-window", "--id", str(window_id)], config)

def _tool_open_url(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_launch", True):
        return _tool_error("启动应用未启用")
    url = str(arguments.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return _tool_error("只允许打开 http(s) URL")
    bridged = services.platform_call("open_url", url)
    if bridged is not None:
        return bridged
    return services.niri_action(["spawn", "--", "xdg-open", url], config)

def _tool_key_combo(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_input", True):
        return _tool_error("输入控制未启用")
    keys = arguments.get("keys")
    if not isinstance(keys, list) or not keys:
        return _tool_error("keys 必须是键名数组")
    names = [str(item).strip().lower() for item in keys if str(item).strip()]
    modifiers = {"ctrl", "shift", "alt", "super", "meta"}
    mods = [item for item in names if item in modifiers]
    normal = [item for item in names if item not in modifiers]
    if len(normal) != 1:
        return _tool_error("快捷键需要且只能有一个普通键")
    command = ["wtype"]
    for mod in mods:
        command += ["-M", "logo" if mod in ("super", "meta") else mod]
    command += ["-k", normal[0]]
    for mod in reversed(mods):
        command += ["-m", "logo" if mod in ("super", "meta") else mod]
    return services.run_command(command, config)

def _tool_desktop_move(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_input", True):
        return _tool_error("输入控制未启用")
    try:
        x = int(arguments.get("x"))
        y = int(arguments.get("y"))
    except (TypeError, ValueError):
        query = str(arguments.get("query") or arguments.get("title") or "").strip()
        element = None
        if query and services.grounding is not None:
            scene = services.grounding.observe("desktop")
            element = services.grounding.locate(scene, query)
        center = (element.center if element is not None else (0, 0))
        if not center or center == (0, 0):
            return _tool_error("缺少有效的屏幕坐标或可定位的桌面控件")
        x, y = int(center[0]), int(center[1])
    moved = services.run_command(["ydotool", "mousemove", "--absolute", str(x), str(y)], config)
    if not moved.get("ok"):
        return _tool_error("无法移动指针：需要运行 ydotoold（" + str(moved.get("error") or "") + "）")
    if name == "desktop_move":
        return moved
    button = str(arguments.get("button") or "left").lower()
    code = {"left": "0xC0", "right": "0xC1", "middle": "0xC2"}.get(button, "0xC0")
    return services.run_command(["ydotool", "click", code], config)

def _tool_type_text(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_input", True):
        return _tool_error("键盘输入未启用")
    text = str(arguments.get("text") or "")
    if not text:
        return _tool_error("没有要输入的文本")
    bridged = services.platform_call("type_text", text)
    if bridged is not None:
        return bridged
    return services.run_command(["wtype", "--", text], config)

def _tool_press_key(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_input", True):
        return _tool_error("键盘输入未启用")
    key = str(arguments.get("key") or "").strip()
    if not re.match(r"^[A-Za-z0-9_+\-]+$", key):
        return _tool_error("无效的按键名称")
    bridged = services.platform_call("press_key", key)
    if bridged is not None:
        return bridged
    return services.run_command(["wtype", "-k", key], config)

def _tool_set_clipboard(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_clipboard", True):
        return _tool_error("剪贴板操作未启用")
    bridged = services.platform_call("set_clipboard", str(arguments.get("text") or ""))
    if bridged is not None:
        return bridged
    return services.run_command(["wl-copy"], config, input_text=str(arguments.get("text") or ""))

def _tool_get_clipboard(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_clipboard", True):
        return _tool_error("剪贴板操作未启用")
    bridged = services.platform_call("get_clipboard")
    result = bridged if bridged is not None else services.run_command(
        ["wl-paste", "--no-newline"], config)
    if isinstance(result, dict) and result.get("ok") is True:
        text = str(result.get("output") or "")
        if not text.strip():
            result = {**result, "output": "（剪贴板为空）"}
    return result

def _tool_read_focused_app_text(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_clipboard", True) or not cc.get("allow_input", True):
        return _tool_error("需要同时开启输入和剪贴板权限")
    try:
        window_id = int(arguments.get("window_id")) if arguments.get("window_id") else None
    except (TypeError, ValueError):
        window_id = None
    try:
        limit = int(arguments.get("max_chars") or 24000)
    except (TypeError, ValueError):
        limit = 24000
    return services.read_focused_text(config, window_id, max(1000, min(120000, limit)))

def _tool_office(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_documents", True):
        return _tool_error("文档协作未启用")
    office_cfg = config.get("office") if isinstance(config.get("office"), dict) else {}
    if office_cfg.get("enabled", True) is False:
        return _tool_error("Office 协作已关闭")
    service = services.office_collaboration()
    window_id = str(arguments.get("window_id") or "")
    try:
        if name == "office_get_status":
            return service.status()
        if name == "office_get_context":
            return service.inspect_selection(window_id=window_id)
        if name == "office_insert_text":
            return service.insert_text(
                str(arguments.get("text") or ""),
                arguments.get("style") if isinstance(arguments.get("style"), dict) else {},
                window_id=window_id,
            )
        if name == "office_insert_table":
            rows = arguments.get("rows")
            if not isinstance(rows, list) or any(not isinstance(row, list) for row in rows):
                return _tool_error("rows 必须是二维数组")
            return service.insert_table(
                rows,
                arguments.get("style") if isinstance(arguments.get("style"), dict) else {},
                header_rows=int(arguments.get("header_rows") or 0),
                window_id=window_id,
            )
        if name == "office_format_selection":
            style = arguments.get("style")
            if not isinstance(style, dict) or not style:
                return _tool_error("缺少排版样式")
            return service.format_selection(style, window_id=window_id)
        if name == "office_insert_image":
            path = str(arguments.get("path") or "")
            options = {key: arguments.get(key) for key in (
                "width", "height", "alignment", "caption", "alt_text"
            ) if arguments.get(key) not in (None, "")}
            return service.insert_image(path, options, window_id=window_id)
        if name == "office_edit_selected_image":
            context = service.inspect_selection(window_id=window_id, save_image=True)
            selection = context.get("selection") if isinstance(context, dict) else {}
            if not isinstance(selection, dict) or selection.get("kind") != "image":
                return _tool_error("请先在文档中单击选中要编辑的图片")
            edited = services.office_image_editor().edit(
                str(selection.get("path") or ""),
                str(arguments.get("prompt") or ""),
                mask=str(arguments.get("mask") or ""),
            )
            replaced = service.replace_selected_image(
                str(edited.get("path") or ""), window_id=window_id
            )
            return {"ok": True, "output": {
                "source": selection.get("path"), "edited": edited,
                "replacement": replaced,
            }}
    except Exception as error:
        return _tool_error(f"Office 协作失败：{error}")

def _tool_web_search(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_web", True):
        return _tool_error("联网搜索未启用")
    query = str(arguments.get("query") or "").strip()
    if not query:
        return _tool_error("缺少搜索关键词")
    try:
        limit = max(1, min(10, int(arguments.get("limit") or 6)))
    except (TypeError, ValueError):
        limit = 6
    emit_tool_output(f"搜索: {query}")
    results = services.web_search(query, limit)
    if not results:
        return _tool_error("搜索没有返回结果（网络可能受限）")
    emit_tool_output(f"搜索完成: {len(results)} 条")
    return {"ok": True, "output": results}

def _tool_read_url(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_web", True):
        return _tool_error("联网搜索未启用")
    url = str(arguments.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return _tool_error("只允许读取 http(s) URL")
    emit_tool_output(f"读取 URL: {url}")
    try:
        final_url, text, size = services.read_url(url)
    except Exception as error:
        return _tool_error(f"读取网页失败：{error}")
    if not text.strip():
        return _tool_error("该页面没有可提取的文本")
    emit_tool_output(f"网页读取完成: {size} 字节")
    return {"ok": True, "output": {"url": final_url, "bytes": size,
                                   "truncated": size > 200_000, "text": text}}

def _tool_create_document(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_documents", True):
        return _tool_error("文档生成未启用")
    emit_tool_output("生成文档中")
    result = services.create_document(arguments, config)
    if result.get("ok"):
        emit_tool_output("文档生成完成")
    return result

def _tool_run_shell(services: ToolServices, name: str, config: dict, arguments: dict, session_id: str, cc: dict) -> dict:
    if not cc.get("allow_shell", False):
        return _tool_error("Shell 操作未启用；请在 Agent 设置中明确开启")
    command = str(arguments.get("command") or "").strip()
    if not command:
        return _tool_error("缺少 shell 命令")
    stream = getattr(services, "stream_command", None)
    if callable(stream) and _TOOL_STREAM.get() is not None:
        return stream(command, config, on_output=emit_tool_output)
    return services.run_command(command, config, shell=True)

def _tool_delegate_subagents(services: ToolServices, name: str, config: dict,
                             arguments: dict, session_id: str, cc: dict) -> dict:
    goal = str(arguments.get("goal") or "").strip()
    specs = arguments.get("subagents")
    if not goal:
        return _tool_error("缺少子代理任务目标")
    if not isinstance(specs, list) or not specs:
        return _tool_error("至少需要一个 subagent")
    if len(specs) > 4:
        return _tool_error("一次最多委派 4 个 subagent")
    if not callable(services.delegate_subagents):
        return _tool_error("子代理运行时不可用")
    action = current_action.get()
    cancellation = None
    done = None
    if action is not None and callable(action.cancelled):
        cancellation = threading.Event()
        if action.cancelled():
            cancellation.set()
        else:
            done = threading.Event()

            def watch() -> None:
                while not done.wait(0.25):
                    if action.cancelled():
                        cancellation.set()
                        return

            threading.Thread(target=watch, daemon=True,
                             name="clavis-subagent-cancel").start()
    try:
        return services.delegate_subagents(
            goal, specs, parent_session=session_id,
            cancellation=cancellation)
    finally:
        if done is not None:
            done.set()


_EARLY_TOOL_HANDLERS: dict[str, Callable[..., dict]] = {
    "load_skill": _tool_load_skill,
    "manage_mcp": _tool_manage_mcp,
    "manage_skill": _tool_manage_mcp,
    "ocr_image": _tool_ocr_image,
    "read_attachment": _tool_read_attachment,
}

_TOOL_HANDLERS: dict[str, Callable[..., dict]] = {
    "analyze_image": _tool_analyze_image,
    "android_current_activity": _tool_android_current_activity,
    "android_find_and_tap": _tool_android_find_and_tap,
    "android_input_text": _tool_android_input_text,
    "android_keyevent": _tool_android_keyevent,
    "android_list_apps": _tool_android_list_apps,
    "android_screenshot": _tool_android_screenshot,
    "android_semantic": _tool_android_semantic,
    "android_swipe": _tool_android_swipe,
    "android_tap": _tool_android_tap,
    "android_ui_dump": _tool_android_ui_dump,
    "annotate_document": _tool_annotate_document,
    "app_task": _tool_app_task,
    "capture_screen": _tool_capture_screen,
    "close_window": _tool_close_window,
    "create_document": _tool_create_document,
    "delegate_subagents": _tool_delegate_subagents,
    "desktop_click": _tool_desktop_move,
    "desktop_move": _tool_desktop_move,
    "focus_monitor": _tool_focus_monitor,
    "focus_window": _tool_focus_window,
    "get_clipboard": _tool_get_clipboard,
    "key_combo": _tool_key_combo,
    "list_audio_devices": _tool_list_audio_devices,
    "list_installed_apps": _tool_list_installed_apps,
    "list_monitors": _tool_list_monitors,
    "list_transfer_devices": _tool_list_transfer_devices,
    "list_windows": _tool_list_windows,
    "move_window_to_monitor": _tool_focus_monitor,
    "open_url": _tool_open_url,
    "press_key": _tool_press_key,
    "pull_file_from_device": _tool_list_transfer_devices,
    "read_focused_app_text": _tool_read_focused_app_text,
    "read_url": _tool_read_url,
    "receive_files_from_phone": _tool_list_transfer_devices,
    "run_shell": _tool_run_shell,
    "send_file_to_device": _tool_list_transfer_devices,
    "set_audio_volume": _tool_set_audio_volume,
    "set_clipboard": _tool_set_clipboard,
    "set_default_audio_device": _tool_set_default_audio_device,
    "toggle_fullscreen": _tool_toggle_fullscreen,
    "translate_screen": _tool_capture_screen,
    "translate_text": _tool_capture_screen,
    "type_text": _tool_type_text,
    "web_search": _tool_web_search,
}


EARLY_TOOL_HANDLERS = _EARLY_TOOL_HANDLERS
TOOL_HANDLERS = _TOOL_HANDLERS


def execute_tool(services: ToolServices, name: str, arguments: dict,
                 config: dict, session_id: str = "") -> dict:
    """Dispatch one capability call to its registered handler.

    Handlers own parameter validation, permission checks and result shaping.
    The registry keeps each capability independent and testable instead of
    growing one if/elif chain.
    """
    name = str(name or "")
    arguments = arguments if isinstance(arguments, dict) else {}

    if name.startswith("mcp__"):
        if services.mcp_config(config).get("enabled") is False:
            return services.error("MCP 工具未启用")
        if not services.mcp_allowed(name, config):
            return services.error(
                "扩展工具未授权：" + name + "（需在 extensions.allowed_tools 中列出）")
        return services.mcp_call(config, name, services.parse_arguments(arguments))

    handler = _EARLY_TOOL_HANDLERS.get(name)
    if handler is not None:
        return handler(services, name, config, arguments, session_id, {})

    cc = services.computer_config(config)
    if cc.get("enabled") is False:
        return services.error("电脑操作已在 Agent 设置中关闭")

    if name.startswith("office_"):
        return _tool_office(services, name, config, arguments, session_id, cc)
    handler = _TOOL_HANDLERS.get(name)
    if handler is not None:
        return handler(services, name, config, arguments, session_id, cc)
    return services.error("未知工具：" + name)
