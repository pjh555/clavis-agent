"""Android app operator: single-step primitives and multi-step app tasks.

The daemon supplies every external action through :class:`AndroidOperatorServices`.
This module owns the Android-specific reasoning loops but no process globals.
"""
from __future__ import annotations

import base64
import json
import mimetypes
import hashlib
import os
import re
import socket
import subprocess
import threading
import time
import urllib
import uuid
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from aif.cognitive.base import ModelRequest
from aif.surfaces import parse_blocks
from ..action_context import current_action
from ..grounding import CompositeGrounding, GroundedElement, GroundedScene
from ..control import (ControlContext, ControlDirective, ControlExecutor,
                       ControlPlan, LlmControlPlanner, RuleControlPlanner,
                       dialog_visible, reground_plan, screen_changed)
from ..control_flow import start_session
from ..control_program import ControlProgramBuilder
from ..app_state import detect_app_state
from ..terminal.icon_grounding import (find_close_icon, has_close_icon,
                                       image_diff_ratio, image_is_blank)
from ..operations import OperationJournal

from ..platform_tools import tool_error
from .android_navigation import (
    DESTINATION_LABELS, ENTRY_LABELS, SETTINGS_PACKAGE, load_battery_route,
    matches_battery_goal,
)

_ANDROID_ACTIVITY_CACHE: dict = {}
_ANDROID_ACTIVITY_LOCK = threading.RLock()
_LOCATED_LABEL_CACHE: dict[tuple[str, str], dict | None] = {}
_DISMISS_WORDS = re.compile(
    r"关闭|跳过|以后再说|暂不|暂缓|知道了|我知道了|不再提示|"
    r"close|skip|not now|later|dismiss|✕|×", re.I)
_MODAL_WORDS = re.compile(
    r"会员|vip|开通|续费|订阅|登录|注册|广告|活动|升级|更新|权限|通知|"
    r"隐私|协议|购买|支付|优惠|礼包|福利|抽奖|弹窗|任务|签到|积分|奖励|红包", re.I)


@dataclass(frozen=True)
class AndroidOperatorServices:
    execute_tool: Callable[..., dict]
    load_config: Callable[[], dict]
    adb: Callable[..., dict]
    android_serial: Callable[[dict], str]
    android_apps: Callable[[], list[dict]]
    find_installed_app: Callable[[str], dict | None]
    mcp_call_tool: Callable[..., dict]
    mcp_refresh: Callable[..., dict]
    mcp_servers_config: Callable[[dict], dict]
    mcp_full_name: Callable[[str, str], str]
    desktop_app_for: Callable[[str], dict | None]
    desktop_click: Callable[..., dict]
    desktop_focus_is_app: Callable[..., bool]
    desktop_goal_verified: Callable[..., bool]
    desktop_message_flow: Callable[..., Any]
    desktop_observe: Callable[[dict], dict]
    desktop_semantic_plan: Callable[..., dict]
    desktop_type_text: Callable[..., dict]
    desktop_window_for: Callable[..., dict | None]
    niri_action: Callable[..., dict]
    send_key: Callable[..., dict]
    clean_ocr_text: Callable[[str], str]
    deepseek_ocr: Callable[..., tuple[str, int]]
    deepseek_ready: Callable[[dict], bool]
    prepare_ocr_image: Callable[..., tuple[str, int, int]]
    vision_detect: Callable[..., list[dict]] | None
    control_memory: Any | None
    control_planner: Any | None
    control_sessions: Any | None
    calibrator: Any | None
    preferences: Any | None
    icon_templates: Any | None
    ui_tracker: Any | None
    skills: Any | None
    user_model: Any | None
    screen_capture: Callable[[], Any]
    vision_provider: Callable[[], Any]
    surface_provider: Callable[[], Any]
    state_dir: Path
    app_risk_words: Any


_MOBILE_MUTATIONS = frozenset({
    "mobile_launch_app", "mobile_click_on_screen_at_coordinates",
    "mobile_type_keys", "mobile_swipe_on_screen", "mobile_press_button",
})
_ACTIVITY = re.compile(r"(?<![\w.])([a-zA-Z_][\w]*(?:\.[\w]+)+)(?:/([\w.$]+))?")


def _activity(value: object) -> tuple[str, str]:
    match = _ACTIVITY.search(str(value or ""))
    if not match:
        return ("", "")
    package, component = match.groups()
    component = component or ""
    return package, package + component if component.startswith(".") else component


class _AndroidStop(Exception):
    def __init__(self, result: dict):
        self.result = result


class _AndroidExecution:
    """One pinned device and durable receipts for its input commands."""
    def __init__(self, services: AndroidOperatorServices, config: dict, device: str,
                 *, has_adb: bool):
        self.services = services
        self.config = config
        self.device = device
        # Do not assume an MCP handle is a verified alias for a different ADB serial.
        self.has_adb = has_adb
        self.journal = OperationJournal(services.state_dir / "aif.sqlite3")
        self.parent = current_action.get()
        self.prefix = ((self.parent.operation_id if self.parent else "")
                       or f"android:{uuid.uuid4().hex}")
        self.sequence = 0
        self.scene = ("", "")
        self.controls_digest = ""
        self.expected_package = ""

    def check_stop(self) -> None:
        if self.parent and self.parent.cancelled():
            raise _AndroidStop({**tool_error("已停止发送 Android 输入"), "cancelled": True})

    def foreground(self, *, adb_only: bool = False) -> tuple[str, str]:
        if not adb_only:
            result = _mobile_mcp_call(self.services, "mobile_get_foreground_app",
                                      {"device": self.device})
            if result.get("ok"):
                value = _activity(result.get("output"))
                if value[0]:
                    return value
        if self.has_adb:
            result = self.services.adb(self.config, ["shell", "dumpsys", "activity", "activities"])
            for line in str(result.get("output") or "").splitlines() if result.get("ok") else ():
                if "mResumedActivity" in line or "topResumedActivity" in line:
                    value = _activity(line)
                    if value[0]:
                        return value
        return ("", "")

    def dispatch(self, name: str, arguments: dict, invoke: Callable[[], dict], *,
                 launch: bool = False, target: str = "", adb_only: bool = False) -> dict:
        self.check_stop()
        before = self.foreground(adb_only=adb_only)
        self.check_stop()
        same_scene = (before[0] == self.scene[0] and
                      (not self.scene[1] or before[1] == self.scene[1]))
        if not launch and (not before[0] or not same_scene or
                           (self.expected_package and before[0] != self.expected_package)):
            raise _AndroidStop(tool_error("Android 前台界面已改变，已阻止输入"))
        if (name == "mobile_click_on_screen_at_coordinates" or
                (adb_only and arguments.get("args", [None, None, None])[2:3] == ["tap"])):
            if self.controls_digest:
                live = _mobile_mcp_call(
                    self.services, "mobile_list_elements_on_screen",
                    {"device": self.device, "format": "json"})
                if _controls_digest(live) != self.controls_digest:
                    raise _AndroidStop(tool_error("Android 控件布局已改变，已阻止点击"))
            self.check_stop()
        self.sequence += 1
        operation_id = f"{self.prefix}:android:{self.sequence}"
        binding = {"device": self.device, "foreground": list(before),
                   "controls": self.controls_digest,
                   "payload_hash": self.journal.arguments_hash(arguments)}
        token = None
        try:
            record = self.journal.begin(
                operation_id=operation_id, capability=name, arguments=binding,
                task_id=self.parent.task_id if self.parent else "",
                session_id=self.parent.session_id if self.parent else "")
            if record.status != "pending":
                raise _AndroidStop(self.unknown(operation_id, "Android 动作已有记录，未重放"))
            token = self.journal.claim(operation_id)
            if not token:
                raise _AndroidStop(self.unknown(operation_id, "Android 动作已被其他执行者占用"))
            self.check_stop()
            if not self.journal.mark_running(operation_id, token):
                raise OSError("Android action admission failed")
            if self.parent and self.parent.cancelled():
                if not self.journal.defer_preflight(operation_id, token):
                    raise OSError("Android cancellation receipt was rejected")
                self.check_stop()
        except _AndroidStop:
            if token:
                self.journal.release(operation_id, token)
            raise
        except Exception as error:
            raise _AndroidStop(self.unknown(operation_id, f"Android 动作无法登记：{error}")) from error
        try:
            result = invoke()
            if result.get("not_dispatched") is True and not result.get("uncertain"):
                if not self.journal.defer_preflight(operation_id, token):
                    raise OSError("Android pre-dispatch result was rejected")
                return result
            acknowledged = result.get("ok") is True and not result.get("uncertain")
            after = self.foreground(adb_only=adb_only) if acknowledged else ("", "")
            if acknowledged and launch and target and after[0] != target:
                # The system can acknowledge launch before the Activity appears.
                for _ in range(12):
                    if self.parent and self.parent.cancelled():
                        break
                    time.sleep(0.15)
                    after = self.foreground(adb_only=adb_only)
                    if after[0] == target:
                        break
            verified = bool(after[0] and (not launch or not target or after[0] == target))
            error = ("" if acknowledged and verified else
                     str(result.get("error") or "Android 动作未在同一设备上取得可核验回执"))
            if not self.journal.finish(
                    operation_id=operation_id, token=token, ok=acknowledged and verified,
                    output={"foreground": list(after)} if verified else None,
                    error=error, uncertain=not (acknowledged and verified)):
                raise OSError("Android action receipt was rejected")
        except Exception as error:
            message = str(error)
            try:
                self.journal.finish(operation_id=operation_id, token=token,
                                    ok=False, error="Android receipt missing", uncertain=True)
            except Exception as journal_error:
                message = f"{message}; receipt finalize failed: {journal_error}"
            raise _AndroidStop(self.unknown(operation_id, message)) from error
        if not acknowledged or not verified:
            raise _AndroidStop(self.unknown(operation_id, error))
        return {**result, "action_id": operation_id, "foreground_after": list(after)}

    @staticmethod
    def unknown(operation_id: str, error: str) -> dict:
        return {**tool_error(error), "uncertain": True, "action_id": operation_id}


_ANDROID_EXECUTION: ContextVar[_AndroidExecution | None] = ContextVar(
    "android_execution", default=None)


def _controls_digest(result: dict) -> str:
    if not result.get("ok"):
        return ""
    raw = str(result.get("output") or "")
    try:
        controls = json.loads(raw[raw.index("["):raw.rindex("]") + 1])
    except (ValueError, TypeError):
        return ""
    if not isinstance(controls, list) or not controls:
        return ""
    identity = [(item.get("ref"), item.get("identifier"), item.get("type"),
                 item.get("coordinates"), item.get("text"))
                for item in controls if isinstance(item, dict)]
    return OperationJournal.arguments_hash({"controls": identity}) if identity else ""


def _run_android(services: AndroidOperatorServices, config: dict, execute: Callable) -> dict:
    device = _mobile_device(services, config)
    if not device:
        return tool_error("没有可用的 Android 设备")
    settings = config.get("computer_control")
    bound = {**config, "computer_control": {
        **(settings if isinstance(settings, dict) else {}), "adb_serial": device}}
    execution = _AndroidExecution(services, bound, device,
                                  has_adb=services.android_serial(config) == device)

    def adb(_config, args):
        is_input = list(args[:2]) in (["shell", "input"], ["shell", "monkey"])
        if not execution.has_adb:
            error = {**tool_error("Android 设备无法映射到同一 ADB 序列号"),
                     "not_dispatched": True}
            if is_input:
                raise _AndroidStop(error)
            return error
        if is_input:
            launch = args[1] == "monkey"
            target = str(args[args.index("-p") + 1]) if launch and "-p" in args else ""
            return execution.dispatch("android.adb." + args[1], {"args": args},
                                      lambda: services.adb(bound, args),
                                      launch=launch, target=target, adb_only=True)
        return services.adb(bound, args)

    token = _ANDROID_EXECUTION.set(execution)
    try:
        execution.check_stop()
        return execute(replace(services, adb=adb,
                               android_serial=lambda _: device if execution.has_adb else ""),
                       bound, device)
    except _AndroidStop as error:
        return error.result
    finally:
        _ANDROID_EXECUTION.reset(token)


def _android_foreground(services: AndroidOperatorServices) -> dict:
    """Real foreground Android activity — more accurate than a wrapper exe."""
    now = time.time()
    with _ANDROID_ACTIVITY_LOCK:
        cached = _ANDROID_ACTIVITY_CACHE.get("value") or {}
        if now - float(_ANDROID_ACTIVITY_CACHE.get("ts") or 0) < 10 and cached:
            return cached
    result: dict = {}
    try:
        raw = services.execute_tool("android_current_activity", {}, services.load_config())
        line = str(raw.get("output") or "") if raw.get("ok") else ""
        match = re.search(r"(?:com\.[\w.]+)/[\w.$]+", line)
        if match:
            package = match.group(0).split("/", 1)[0]
            result = {"line": line[:200], "package": package,
                      "activity": match.group(0).split("/", 1)[1]}
    except Exception:
        pass
    with _ANDROID_ACTIVITY_LOCK:
        _ANDROID_ACTIVITY_CACHE.update({"ts": now, "value": result})
    return result

def _android_ui_nodes(services: AndroidOperatorServices, config: dict) -> tuple[dict | None, dict]:
    serial = services.android_serial(config)
    if not serial:
        return None, tool_error("没有可用的 ADB Android 设备")
    # uiautomator can transiently fail while an app animates; the dump command
    # result is not authoritative, the XML cat is.
    services.adb(config, ["shell", "uiautomator", "dump", "/sdcard/window_dump.xml"])
    cat = services.adb(config, ["shell", "cat", "/sdcard/window_dump.xml"])
    if not cat.get("ok"):
        return None, cat
    raw = cat.get("output") or ""
    start = raw.find("<hierarchy")
    end = raw.rfind("</hierarchy>")
    if start < 0 or end < start:
        return None, tool_error("uiautomator 没有返回有效 XML")
    xml_text = raw[start:end + len("</hierarchy>")]
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as error:
        return None, tool_error(f"无法解析 Android UI XML：{error}")
    nodes = []

    def visit(element, depth=0):
        if len(nodes) >= 160:
            return
        attrs = element.attrib
        bounds = attrs.get("bounds", "")
        match = re.match(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", bounds)
        center = None
        if match:
            x1, y1, x2, y2 = map(int, match.groups())
            center = [int((x1 + x2) / 2), int((y1 + y2) / 2)]
        text = attrs.get("text", "")
        desc = attrs.get("content-desc", "")
        resource = attrs.get("resource-id", "")
        clickable = attrs.get("clickable", "false") == "true"
        scrollable = attrs.get("scrollable", "false") == "true"
        if text or desc or clickable or scrollable or (resource and depth <= 8):
            nodes.append({
                "depth": depth,
                "text": text,
                "description": desc,
                "resource_id": resource,
                "class": attrs.get("class", ""),
                "bounds": bounds,
                "center": center,
                "clickable": clickable,
                "scrollable": scrollable,
                "package": attrs.get("package", ""),
            })
        for child in list(element):
            visit(child, depth + 1)

    visit(root)
    package = ""
    if len(root):
        package = root[0].attrib.get("package", "")
    return {"package": package, "rotation": root.attrib.get("rotation", "0"), "nodes": nodes}, {"ok": True}

def _android_tap_node(services: AndroidOperatorServices, config: dict, node: dict) -> dict:
    point = _node_click_point(services, node)
    if not point:
        return tool_error("该 UI 节点没有可点击坐标")
    return services.adb(config, ["shell", "input", "tap", str(int(point[0])), str(int(point[1]))])

def _android_find_node(services: AndroidOperatorServices, nodes: list[dict], query: str) -> dict | None:
    """Locate a UIA node through the shared grounding port."""
    needle = str(query or "").strip()
    if not needle:
        return None
    elements = []
    mapping = {}
    for index, node in enumerate(nodes):
        center = node.get("center")
        if not center:
            continue
        bounds = (0, 0, 0, 0)
        match = re.match(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]",
                         str(node.get("bounds") or ""))
        if match:
            x1, y1, x2, y2 = (int(value) for value in match.groups())
            bounds = (x1, y1, max(0, x2 - x1), max(0, y2 - y1))
        resource_id = str(node.get("resource_id") or "")
        label = str(node.get("text") or node.get("description") or resource_id)
        confidence = 0.9 if (node.get("text") or node.get("description")) else (
            0.6 if resource_id else 0.4)
        element = GroundedElement(
            id=str(index), role=str(node.get("class") or "android"),
            text=label, bounds=bounds,
            center=(int(center[0]), int(center[1])),
            confidence=confidence, source="uia",
            actionable=bool(node.get("clickable") or center),
            state={"resource_id": resource_id,
                   "description": str(node.get("description") or ""),
                   "package": str(node.get("package") or "")})
        elements.append(element)
        mapping[element.id] = node
    found = CompositeGrounding.locate(GroundedScene("android", tuple(elements)), needle)
    return mapping.get(found.id) if found is not None else None

def _android_environment(services: AndroidOperatorServices, config: dict) -> dict:
    serial = services.android_serial(config)
    if not serial:
        return {"connected": False}
    apps = services.android_apps()
    result = {"connected": True, "serial": serial, "apps": apps[:30]}
    activity = services.adb(config, ["shell", "dumpsys", "activity", "activities"])
    if activity.get("ok"):
        for line in (activity.get("output") or "").splitlines():
            if "topResumedActivity" in line or "mResumedActivity" in line:
                result["activity"] = line.strip()
                break
    return result

def _mobile_mcp_tool(services: AndroidOperatorServices, tool_name: str) -> str:
    return services.mcp_full_name("mobile-mcp", tool_name)

def _mobile_mcp_call(services: AndroidOperatorServices, tool_name: str, arguments: dict) -> dict:
    full = _mobile_mcp_tool(services, tool_name)
    if not full:
        config = services.load_config()
        if services.mcp_servers_config(config).get("mobile-mcp"):
            services.mcp_refresh("mobile-mcp", config)
            full = _mobile_mcp_tool(services, tool_name)
    if not full:
        return {**tool_error("mobile-mcp 未配置或未加载"), "not_dispatched": True}
    execution = _ANDROID_EXECUTION.get()
    invoke = lambda: services.mcp_call_tool(services.load_config(), full, arguments)
    if execution and arguments.get("device") not in (None, execution.device):
        raise _AndroidStop(tool_error("MCP Android 目标与任务绑定不一致"))
    if execution and tool_name in _MOBILE_MUTATIONS:
        launch = tool_name == "mobile_launch_app"
        return execution.dispatch(tool_name, arguments, invoke, launch=launch,
                                  target=str(arguments.get("packageName") or ""))
    # Read-only mobile-mcp calls can hang on a dead subprocess. They are
    # advisory; bound them so the ADB fallback can take over.
    timeout = float(os.environ.get("CLAVIS_MOBILE_MCP_TIMEOUT", "8") or 8)
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(invoke)
        return future.result(timeout=max(1.0, timeout))
    except FutureTimeout:
        return {**tool_error("mobile-mcp 读取超时"), "not_dispatched": True,
                "timeout": True}
    except Exception as error:
        return {**tool_error(str(error)), "not_dispatched": True}
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

_ANDROID_OCR_CACHE: dict[str, tuple[float, list[dict], str, str]] = {}
_ANDROID_ICON_CACHE: dict[str, tuple[float, list[dict]]] = {}
_ANDROID_REGION_CACHE: dict[str, tuple[float, str]] = {}


def _screen_digest(path: str) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def _vision_nodes(services: AndroidOperatorServices, path: str,
                  width: int, height: int) -> list[dict]:
    detect = services.vision_detect
    if detect is None:
        return []
    try:
        boxes = detect(path, width, height) or []
    except Exception:
        return []
    nodes = []
    for index, item in enumerate(boxes[:80]):
        if not isinstance(item, dict):
            continue
        bounds = item.get("bounds") or (0, 0, 0, 0)
        x, y, w, h = (int(value) for value in (list(bounds) + [0, 0, 0, 0])[:4])
        if w <= 0 or h <= 0:
            continue
        nodes.append({
            "ref": "", "type": "vision", "text": str(item.get("text") or ""),
            "identifier": str(item.get("role") or ""), "x": x, "y": y,
            "width": w, "height": h, "center": [x + w // 2, y + h // 2],
            "source": "vision", "confidence": float(item.get("confidence") or 0.6),
            "ordinal": index + 1,
        })
    return nodes


def _android_ocr_timeout(config: dict) -> int:
    settings = config.get("computer_control")
    settings = settings if isinstance(settings, dict) else {}
    try:
        return max(5, min(60, int(settings.get("ocr_timeout") or 20)))
    except (TypeError, ValueError):
        return 20


def _android_ocr_nodes(services: AndroidOperatorServices, config: dict, width: int, height: int) -> tuple[list[dict], str, str]:
    """Read the visible screen when the accessibility tree is sparse.

    This is the generic perception fallback used by the app operator.  It does
    not depend on any app; it turns OCR/vision boxes into tappable candidates.
    """
    shot = _android_screenshot(services, config)
    if not shot.get("ok"):
        return [], "", ""
    path = str((shot.get("output") or {}).get("path") or "")
    if not path:
        return [], "", ""
    digest = _screen_digest(path)
    cached = _ANDROID_OCR_CACHE.get(digest)
    # Identical pixels are safe to reuse for longer; this avoids re-running a
    # slow cloud OCR between two control steps on an unchanged screen.
    if cached is not None and time.time() - cached[0] < 60:
        return list(cached[1]), cached[2], cached[3]
    prepared, original_w, original_h = services.prepare_ocr_image(path)
    prepared_w, prepared_h = original_w, original_h
    try:
        from PIL import Image
        with Image.open(prepared) as image:
            prepared_w, prepared_h = image.size
    except Exception:
        pass
    if not services.deepseek_ready(config):
        return _vision_nodes(services, path, width, height), "", path

    def useful(parsed: list[dict]) -> list[dict]:
        return [block for block in parsed
                if str(block.get("text") or "").strip()
                and str(block.get("text") or "").strip().casefold() != "image"]

    raw = ""
    blocks: list[dict] = []
    # Game/SurfaceView screenshots often make the layout OCR return a single
    # "image" block. Fall back to plain text OCR so the operator can at least
    # read labels for verification and planning.
    for _attempt in range(1):
        try:
            raw, pages = services.deepseek_ocr(
                config, Path(prepared), "rich_layout_recognition",
                timeout=_android_ocr_timeout(config))
        except Exception:
            return _vision_nodes(services, path, width, height), "", path
        blocks = parse_blocks(raw)
        if not blocks and pages:
            try:
                blocks = parse_blocks("\n".join(str(page) for page in pages))
            except Exception:
                blocks = []
        if useful(blocks):
            break
    text_only = ""
    if not useful(blocks):
        try:
            text_only, _ = services.deepseek_ocr(
                config, Path(prepared), "text_recognition",
                timeout=_android_ocr_timeout(config))
        except Exception:
            text_only = ""
    blocks = useful(blocks)
    scale_x = (width / prepared_w) if prepared_w else 1.0
    scale_y = (height / prepared_h) if prepared_h else 1.0
    nodes = []
    for index, block in enumerate(blocks[:80]):
        text = str(block.get("text") or "").strip()
        if not text:
            continue
        x1, y1 = int(block.get("x1") or 0), int(block.get("y1") or 0)
        x2, y2 = int(block.get("x2") or 0), int(block.get("y2") or 0)
        if x2 <= x1 or y2 <= y1:
            continue
        # OCR normally returns image pixels.  If it returns normalized boxes,
        # scale them to the device screen.
        if x2 <= 1.0 and y2 <= 1.0:
            x1, y1, x2, y2 = (int(x1 * width), int(y1 * height),
                               int(x2 * width), int(y2 * height))
        elif prepared_w:
            x1, y1, x2, y2 = (int(x1 * scale_x), int(y1 * scale_y),
                               int(x2 * scale_x), int(y2 * scale_y))
        nodes.append({
            "ref": "", "type": "ocr", "text": text, "identifier": "",
            "x": x1, "y": y1, "width": x2 - x1, "height": y2 - y1,
            "center": [(x1 + x2) // 2, (y1 + y2) // 2],
            "source": "ocr", "ordinal": index + 1,
        })
    if not nodes:
        nodes = _vision_nodes(services, path, width, height)
    deduped = []
    seen = set()
    for node in nodes:
        key = (str(node.get("text") or "").casefold(),
               int(node.get("x") or 0) // 8, int(node.get("y") or 0) // 8)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(node)
    nodes = deduped
    text = services.clean_ocr_text(text_only or raw)
    _ANDROID_OCR_CACHE[digest] = (time.time(), list(nodes), text, path)
    if len(_ANDROID_OCR_CACHE) > 32:
        for key in list(_ANDROID_OCR_CACHE)[:-16]:
            _ANDROID_OCR_CACHE.pop(key, None)
    return nodes, text, path

def _android_locate_label(services: AndroidOperatorServices, config: dict, observation: dict, wanted: str,
                          deadline: float | None = None,
                          max_candidates: int = 8) -> dict | None:
    """Locate a visible label deterministically from the screenshot.

    This is the GUI fallback for SurfaceView apps that expose no a11y nodes.
    It finds coloured UI regions, reads each region with the OCR service and
    returns the centre of the region whose text matches ``wanted``.  No vision
    model is involved.
    """
    wanted = str(wanted or "").strip()
    if not wanted:
        return None
    path = str(observation.get("screenshot") or "")
    if not path or not Path(path).is_file():
        return None
    key = (path, wanted.casefold())
    if key in _LOCATED_LABEL_CACHE:
        return _LOCATED_LABEL_CACHE[key]
    result: dict | None = None
    try:
        import cv2
        import numpy as np
        image = cv2.imread(path)
        if image is None:
            return None
        height, width = image.shape[:2]
        hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
        masks = (
            cv2.inRange(hsv, np.array((20, 100, 150)), np.array((40, 255, 255))),
            cv2.inRange(hsv, np.array((90, 80, 120)), np.array((130, 255, 255))),
            cv2.inRange(hsv, np.array((0, 0, 200)), np.array((180, 60, 255))),
        )
        candidates = []
        for mask in masks:
            count, _, stats, centroids = cv2.connectedComponentsWithStats(mask)
            for index in range(1, count):
                x, y, box_w, box_h, area = (int(value) for value in stats[index])
                if area < 300 or box_w < 25 or box_h < 15:
                    continue
                if not height * 0.15 < y < height * 0.9:
                    continue
                candidates.append((area, x, y, box_w, box_h,
                                   int(centroids[index][0]), int(centroids[index][1])))
        candidates.sort(reverse=True)
        from PIL import Image as PilImage
        source = PilImage.open(path).convert("RGB")
        for _area, x, y, box_w, box_h, center_x, center_y in candidates[
                :max(1, int(max_candidates))]:
            if deadline is not None and time.time() >= deadline - 2:
                break
            pad_x, pad_y = 24, 20
            crop = source.crop((max(0, x - pad_x), max(0, y - pad_y),
                                min(width, x + box_w + pad_x),
                                min(height, y + box_h + pad_y)))
            crop.thumbnail((640, 640))
            temp = services.state_dir / f"locate-{uuid.uuid4().hex[:12]}.jpg"
            crop.save(temp, "JPEG", quality=90)
            try:
                text, _ = services.deepseek_ocr(
                    config, temp, "text_recognition",
                    timeout=_android_ocr_timeout(config))
            except Exception:
                continue
            finally:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass
            if wanted.casefold() in str(text or "").casefold():
                result = {"ref": "", "type": "ocr-located", "text": wanted,
                          "identifier": "", "x": x, "y": y,
                          "width": box_w, "height": box_h,
                          "center": [center_x, center_y], "source": "ocr-located"}
                break
    except Exception:
        result = None
    _LOCATED_LABEL_CACHE[key] = result
    return result

def _android_semantic(services: AndroidOperatorServices, config: dict, goal: str, *, confirm: bool = False) -> dict:
    return _run_android(services, config, lambda svc, cfg, device:
                        _android_semantic_bound(svc, cfg, device, goal, confirm=confirm))


def _android_semantic_bound(services, config, device, goal, *, confirm):
    observation = _mobile_observe(services, config, device)
    if not observation.get("nodes"):
        return tool_error("无法读取 Android UI 层级")
    plan = _mobile_semantic_plan(services, config, goal, observation)
    if not plan.get("ok", True):
        return tool_error(str(plan.get("error") or "无法生成 Android 操作计划"))
    action = str(plan.get("action") or "").lower()
    reason = str(plan.get("reason") or "")
    risky = any(word in (goal + " " + reason).lower() for word in (
        "支付", "付款", "下单", "购买", "转账", "删除", "发送", "确认订单", "buy", "pay", "delete"))
    if risky and not confirm and action not in ("observe",):
        return {"ok": True, "requires_confirmation": True, "device": device,
                "plan": plan, "observation": observation}
    executed = _mobile_execute_step(services, config, device, plan, observation)
    if not executed.get("ok"):
        return executed
    after = _mobile_observe(services, config, device) if action != "observe" else observation
    return {"ok": True, "device": device, "plan": plan, "executed": executed,
            "observation": after}

def _android_package_for(services: AndroidOperatorServices, goal: str) -> str:
    """Resolve an Android app name in a natural-language goal.

    Prefer the longest matching name: "QQ音乐" must win over the shorter "QQ"
    app, and no app-specific table is involved.
    """
    text = str(goal or "").casefold()
    best = (0, "")
    for app in services.android_apps():
        name = str(app.get("name") or "")
        package = str(app.get("package") or "")
        if not package:
            continue
        candidates = [(name.casefold(), package)] if name else []
        candidates.append((package.casefold(), package))
        for token, candidate in candidates:
            if token and token in text and len(token) > best[0]:
                best = (len(token), candidate)
    return best[1]

def _android_search_entry(services: AndroidOperatorServices, nodes: list[dict], height: int) -> dict | None:
    """Find a generic search entry/field near the top of the screen."""
    best = None
    best_score = -1
    for node in nodes:
        label = _node_label(services, node)
        if not label or not re.search(r"搜索|search|搜一搜|查询", label, re.I):
            continue
        if re.search(r"搜索历史|搜索发现|热门搜索|我的热搜|微博热搜|清空历史|搜索栏", label, re.I):
            continue
        y = int((node.get("center") or [0, 0])[1])
        if y > max(180, int(height * 0.34)):
            continue
        score = 0
        if "EditText" in str(node.get("type") or ""):
            score += 4
        if re.match(r"^\s*搜索", label):
            score += 2
        if "搜索音乐" in label:
            score += 2
        score += max(0, 100000 - y) // 10000
        if score > best_score:
            best, best_score = node, score
    return best

def _android_find_play_control(services: AndroidOperatorServices, nodes: list[dict], query: str = "") -> dict | None:
    for node in nodes:
        label = _node_label(services, node)
        if re.search(r"(?:^|\s)(?:播放|play)(?:$|\s)", label, re.I):
            return node
    return None

def _android_search_flow(services: AndroidOperatorServices, config: dict, device: str, goal: str,
                         observation: dict) -> tuple[dict, list[dict]]:
    """Generic search pattern: search entry -> field -> query -> submit.

    This is a UI affordance pattern, not an app adapter. It only runs when a
    search affordance and a query are visible/extractable; otherwise the
    planner continues normally.
    """
    query = _goal_query(services, goal)
    if not query:
        return observation, []
    height = int((observation.get("screen") or [0, 1080])[1])
    entry = _android_search_entry(services, observation.get("nodes") or [], height)
    if not entry:
        return observation, []
    steps = [{"action": "tap", "target_text": _node_label(services, entry)[:100],
              "result": "generic search entry"}]
    _android_tap_node(services, config, entry)
    time.sleep(0.8)
    observation = _mobile_observe(services, config, device)
    # If the entry opened a page with a dedicated edit field, focus it.
    field = None
    for node in observation.get("nodes") or []:
        label = _node_label(services, node)
        if "EditText" in str(node.get("type") or "") or re.search(r"搜索音乐|search", label, re.I):
            field = node
            break
    if field:
        _android_tap_node(services, config, field)
        time.sleep(0.3)
    # Clear an old query first; this is harmless on an empty field.
    _mobile_execute_step(services, config, device, {"action": "clear"}, observation)
    steps.append({"action": "clear", "result": "generic field clear"})
    typed = _mobile_mcp_call(services, "mobile_type_keys",
                             {"device": device, "text": query, "submit": True})
    steps.append({"action": "type", "text": query,
                  "result": "ok" if typed.get("ok") else str(typed.get("error") or "failed")})
    time.sleep(0.4)
    _mobile_mcp_call(services, "mobile_press_button", {"device": device, "button": "ENTER"})
    steps.append({"action": "button", "button": "ENTER"})
    time.sleep(2.5)
    return _mobile_observe(services, config, device), steps

def _android_pick_result(services: AndroidOperatorServices, config: dict, device: str, goal: str,
                         observation: dict) -> tuple[dict, list[dict]]:
    query = _goal_query(services, goal)
    if not query:
        return observation, []
    height = int((observation.get("screen") or [0, 1080])[1])
    candidates = []
    for node in observation.get("nodes") or []:
        label = _node_label(services, node)
        if query not in label:
            continue
        if re.search(r"搜索|历史|发现|热搜|搜索音乐|搜索 \"", label, re.I):
            continue
        if int((node.get("center") or [0, 0])[1]) < int(height * 0.18):
            continue
        score = 0
        if "播放歌手" in label or "播放" in label:
            score += 6
        if " - " in label or "·" in label:
            score += 2
        if "EditText" in str(node.get("type") or ""):
            score -= 5
        candidates.append((score, node))
    if not candidates:
        return observation, []
    candidates.sort(key=lambda item: item[0], reverse=True)
    target = candidates[0][1]
    _android_tap_node(services, config, target)
    steps = [{"action": "tap", "target_text": _node_label(services, target)[:120],
              "result": "generic result selection"}]
    time.sleep(1.5)
    observation = _mobile_observe(services, config, device)
    # Some result rows navigate to a detail page with a separate play button.
    if re.search(r"播放|听|play|song|歌", goal, re.I):
        control = _android_find_play_control(services, observation.get("nodes") or [])
        if control:
            _android_tap_node(services, config, control)
            steps.append({"action": "tap", "target_text": _node_label(services, control)[:80],
                          "result": "generic play control"})
            time.sleep(1.5)
            observation = _mobile_observe(services, config, device)
    return observation, steps

def _android_foreground_has(services: AndroidOperatorServices, observation: dict, package: str) -> bool:
    if not package:
        return False
    foreground = str(observation.get("foreground") or "")
    return _activity(foreground)[0] == package

def _android_media_state(services: AndroidOperatorServices, config: dict) -> dict:
    result = services.adb(config, ["shell", "dumpsys", "media_session"])
    if not result.get("ok"):
        return {"playing": False}
    text = result.get("output") or ""
    playing = "state=PLAYING" in text or "state=3" in text
    title = ""
    description = ""
    match = re.search(r"metadata:.*?description=([^\n]+)", text)
    if match:
        description = match.group(1).strip()
        title = description.split(",", 1)[0].strip()
    return {"playing": playing, "title": title, "description": description}

def _android_tap_at(services: AndroidOperatorServices, config: dict, device: str, x_ratio: float, y_ratio: float) -> dict:
    width, height = _mobile_screen_size(services, config, device)
    x = int(width * x_ratio)
    y = int(height * y_ratio)
    mcp = _mobile_mcp_call(services, "mobile_click_on_screen_at_coordinates",
                           {"device": device, "x": x, "y": y})
    if mcp.get("ok") or not mcp.get("not_dispatched") or mcp.get("uncertain"):
        return mcp
    return services.adb(config, ["shell", "input", "tap", str(x), str(y)])

def _android_dismiss_overlay(services: AndroidOperatorServices, config: dict, device: str, observation: dict) -> tuple[dict, dict | None]:
    """Dismiss generic modal/splash overlays without app-specific branches."""
    nodes = list(observation.get("nodes") or [])
    a11y_count = int(observation.get("a11y_nodes") or len(nodes))
    ocr = str(observation.get("ocr_text") or "")
    foreground = str(observation.get("foreground") or "")
    ocr_lines = [line for line in ocr.splitlines() if line.strip()]
    # A full app screen can contain marketing words ("奖励", "活动") without
    # being a modal. Only treat it as one when the text is sparse and centred
    # on such wording, never when it offers a normal page of many labels.
    modal_text = bool(_MODAL_WORDS.search(ocr)) and len(ocr_lines) <= 4
    modal_context = (modal_text
                     or "activity" in foreground.casefold() and "ad" in foreground.casefold())
    # Prefer an explicit close/skip control exposed by accessibility or OCR.
    # Restrict this to overlay-like screens; a normal page may also contain
    # "取消" or "关闭" as ordinary controls.
    if modal_context:
        for node in nodes:
            label = _node_label(services, node)
            if _DISMISS_WORDS.search(label):
                center = node.get("center") or []
                if len(center) == 2:
                    _android_tap_node(services, config, node)
                    time.sleep(0.8)
                    return _mobile_observe(services, config, device), {
                        "action": "dismiss_overlay", "target": label[:80]}

    # Some custom-drawn popups expose no close label.  Only use the generic
    # BACK convention when the accessibility layer is nearly empty and OCR
    # shows modal content; this is a last resort, not an app adapter.
    if a11y_count <= 8 and modal_text:
        # A generic modal/sheet can usually be dismissed with BACK; a blind
        # top-right tap is unreliable because the close icon varies by layout.
        services.adb(config, ["shell", "input", "keyevent", "4"])
        time.sleep(0.8)
        return _mobile_observe(services, config, device), {
            "action": "back_from_overlay", "target": "BACK"}
    return observation, None

def _android_direct_target(services: AndroidOperatorServices, config: dict, device: str, goal: str,
                          observation: dict) -> tuple[dict, list[dict]]:
    """Model-free fallback for simple visible targets (设置 → 电池, 文件 → 下载)."""
    target = _goal_target(services, goal)
    if not target:
        return observation, []
    candidates = []
    for node in observation.get("nodes") or []:
        label = _node_label(services, node)
        if target not in label:
            continue
        if re.search(r"搜索|历史|发现|热搜|输入", label, re.I):
            continue
        center = node.get("center") or []
        if len(center) != 2:
            continue
        score = 0
        if label.strip() == target:
            score += 8
        if "TextView" in str(node.get("type") or ""):
            score += 2
        if int(center[1]) > 0:
            score += 1
        candidates.append((score, node))
    if not candidates:
        return observation, []
    candidates.sort(key=lambda item: item[0], reverse=True)
    node = candidates[0][1]
    _android_tap_node(services, config, node)
    time.sleep(1.2)
    after = _mobile_observe(services, config, device)
    return after, [{"action": "tap", "target_text": _node_label(services, node)[:120],
                    "result": "direct visible target"}]

def _android_actionable(services: AndroidOperatorServices, observation: dict) -> bool:
    """Whether we can locate a UI control from a11y nodes or OCR boxes."""
    if str(observation.get("ocr_text") or "").strip():
        return True
    for node in observation.get("nodes") or []:
        label = str(node.get("text") or "").strip()
        if not label:
            continue
        if node.get("source") != "ocr" or node.get("center"):
            return True
    return False

def _android_goal_verified(services: AndroidOperatorServices, goal: str, observation: dict,
                           history: list[dict] | None = None) -> bool:
    """Generic text-based goal check for screens without a11y labels.

    Seeing a label alone is not success: a "进入排位" goal is not complete just
    because the lobby shows a 排位 button. Require at least one successful GUI
    action before text presence can confirm the goal.
    """
    target = _goal_target(services, goal)
    if not target or target not in str(observation.get("ocr_text") or ""):
        return False
    for step in history or []:
        if str(step.get("action") or "").lower() not in ("tap", "button", "type", "swipe"):
            continue
        if str(step.get("result") or "").lower() in ("ok", "true", "okay"):
            return True
    return False

def _android_install_succeeded(services: AndroidOperatorServices, goal: str, history: list[dict], observation: dict) -> bool:
    """Download/install goals are done when the system installer confirms it."""
    if not re.search(r"下载|安装|download|install", str(goal or ""), re.I):
        return False
    foreground = str(observation.get("foreground") or "")
    if "packageinstaller" not in foreground.casefold():
        return False
    labels = " ".join(str(node.get("text") or "") for node in observation.get("nodes") or [])
    actions = " ".join(str(step.get("text") or step.get("target_text") or "")
                       for step in history)
    return bool(re.search(r"安装|install|完成|打开", actions, re.I)
                or re.search(r"安装完成|已安装|打开", labels, re.I))


def _battery_route(services, config, device, goal, observation) -> dict | None:
    """A miss before any input may fall back. A miss after input may not."""
    if not matches_battery_goal(goal) or not _android_foreground_has(
            services, observation, SETTINGS_PACKAGE):
        return None
    profile = services.state_dir / "android-navigation.json"
    if not profile.is_file():
        return None
    version = services.adb(config, ["shell", "dumpsys", "package", SETTINGS_PACKAGE])
    match = re.search(r"^\s*versionName=(\S+)", str(version.get("output") or ""), re.M)
    screen = observation.get("screen") or []
    route = load_battery_route(profile, device=device,
                               version=match.group(1) if match and version.get("ok") else "",
                               screen=screen)
    if route is None or _activity(observation.get("foreground"))[1] != route.before_activity:
        return None
    nodes = observation.get("nodes") or []
    if any(str(node.get("text") or "").strip().casefold() in DESTINATION_LABELS for node in nodes):
        return None
    targets = [node for node in nodes
               if node.get("ref") and node.get("source") != "ocr"
               and node.get("identifier") in ("android:id/title", "com.android.settings:id/title")
               and str(node.get("text") or "").strip().casefold() in ENTRY_LABELS]
    if len(targets) != 1:
        return None
    action = _mobile_mcp_call(services, "mobile_click_on_screen_at_coordinates",
                              {"device": device, "ref": targets[0]["ref"]})
    if not action.get("ok"):
        return action
    for _ in range(4):
        _ANDROID_EXECUTION.get().check_stop()
        after = _mobile_observe(services, config, device)
        if (_activity(after.get("foreground")) == (SETTINGS_PACKAGE, route.after_activity)
                and after.get("screen") == screen
                and any(str(node.get("text") or "").strip().casefold() in DESTINATION_LABELS
                        for node in after.get("nodes") or [])):
            return {"ok": True, "device": device, "app": SETTINGS_PACKAGE,
                    "navigation": "settings_battery_usage", "action_id": action.get("action_id"),
                    "observation": after}
        time.sleep(0.15)
    return {**tool_error("已操作，但未核验到电池用量页面"), "uncertain": True,
            "action_id": action.get("action_id")}


def _android_app_task(services: AndroidOperatorServices, config: dict, goal: str, *, max_steps: int = 8,
                      confirm: bool = False) -> dict:
    """Generic observe/plan/act/verify loop for arbitrary Android apps."""
    return _run_android(services, config, lambda svc, cfg, device:
                        _android_app_task_bound(svc, cfg, device, goal, max_steps=max_steps,
                                                confirm=confirm))


def _android_control_context(services, config, device, goal: str, observation: dict) -> ControlContext:
    elements = []
    for index, node in enumerate(observation.get("nodes") or []):
        if not isinstance(node, dict) or not node.get("center"):
            continue
        text = str(node.get("text") or node.get("description") or "").strip()
        identifier = str(node.get("identifier") or "")
        source = str(node.get("source") or "uia")
        bounds = (int(node.get("x") or 0), int(node.get("y") or 0),
                  int(node.get("width") or 0), int(node.get("height") or 0))
        raw_confidence = float(node.get("confidence") or (0.85 if source == "uia" else 0.55))
        calibrator = getattr(services, "calibrator", None)
        if calibrator is not None:
            try:
                raw_confidence = calibrator.calibrate(source, raw_confidence)
            except Exception:
                pass
        elements.append(GroundedElement(
            id=str(node.get("ref") or f"node:{index}"),
            role=str(node.get("type") or "control"), text=text or identifier,
            bounds=bounds, center=tuple(int(v) for v in node["center"]),
            confidence=raw_confidence,
            source=source, actionable=True,
            state={"identifier": identifier, "raw": node}))
    foreground = str(observation.get("foreground") or observation.get("app") or "")
    app = foreground.split("/", 1)[0] if "/" in foreground else foreground
    page_key = ""
    state_id = ""
    transition = ""
    tracker = getattr(services, "ui_tracker", None)
    if tracker is not None:
        try:
            state = tracker.observe(
                app=app, activity=foreground,
                text=str(observation.get("ocr_text") or ""),
                elements=elements)
            page_key = state.page_key
            state_id = state.page_key
            transition = "changed" if tracker.transitioned() else "same"
        except Exception:
            pass
    app_category = ""
    if app:
        try:
            from ..surfaces.apps import describe_app
            app_category = str(describe_app(app).category or "")
        except Exception:
            app_category = ""
    state = detect_app_state(
        app=app, activity=foreground, text=str(observation.get("ocr_text") or ""),
        elements=elements, category=app_category)
    return ControlContext(
        app=app,
        activity=foreground,
        ocr_text=str(observation.get("ocr_text") or ""),
        elements=tuple(elements), screenshot=str(observation.get("screenshot") or ""),
        user_goal=goal, page_key=page_key, state_id=state_id,
        transition=transition, app_state=state.as_dict())


def _android_text_after(services, config) -> str:
    """Cheap verification: plain OCR, no layout/vision."""
    try:
        shot = _android_screenshot(services, config)
        path = str((shot.get("output") or {}).get("path") or "")
        if not shot.get("ok") or not path:
            return ""
        prepared, _ow, _oh = services.prepare_ocr_image(path)
        text, _ = services.deepseek_ocr(
            config, Path(prepared), "text_recognition",
            timeout=_android_ocr_timeout(config))
        return services.clean_ocr_text(text)
    except Exception:
        return ""


def _android_refine_plan(plan: ControlPlan, observation: dict) -> ControlPlan:
    """Use local glyph grounding for a small modal close icon."""
    screen = observation.get("screen") or [0, 0]
    width, height = int(screen[0] or 0), int(screen[1] or 0) if len(screen) > 1 else 0
    screenshot = str(observation.get("screenshot") or "")
    if not screenshot or not width or not height:
        return plan
    refined = []
    for directive in plan.directives:
        if (directive.id in ("close", "clear_blocker")
                and directive.target.strip().casefold() in ("x", "×", "✕")):
            icon = find_close_icon(screenshot, width, height)
            if icon is not None:
                directive = ControlDirective(
                    directive.id, directive.instruction, directive.action,
                    directive.target,
                    {**directive.arguments, "x": icon["x"], "y": icon["y"]},
                    directive.expected, max(directive.confidence, 0.9),
                    (icon["x"], icon["y"]))
        refined.append(directive)
    return ControlPlan(plan.goal, plan.app, plan.mode, tuple(refined),
                       plan.rationale + "；X 图标本地精定位")


def _android_control_action(services, config, directive: ControlDirective) -> dict:
    if directive.action == "tap":
        point = directive.coordinates or (
            int(directive.arguments.get("x") or 0),
            int(directive.arguments.get("y") or 0))
        return services.adb(config, ["shell", "input", "tap",
                                     str(point[0]), str(point[1])])
    if directive.action in ("key", "back", "home"):
        key = str(directive.arguments.get("key") or
                  ("back" if directive.action == "back" else "home"))
        if key.casefold() in ("home", "keycode_home"):
            result = services.adb(config, [
                "shell", "am", "start", "-a", "android.intent.action.MAIN",
                "-c", "android.intent.category.HOME"])
            foreground = _android_foreground(services)
            if foreground.get("package"):
                result = {**result, "foreground_after": [
                    str(foreground.get("package") or ""),
                    str(foreground.get("activity") or "")]}
            return result
        key = {"back": "KEYCODE_BACK", "enter": "KEYCODE_ENTER",
               "escape": "KEYCODE_ESCAPE", "tab": "KEYCODE_TAB"}.get(
                   key.casefold(), key)
        return services.adb(config, ["shell", "input", "keyevent", key])
    if directive.action == "type":
        return services.adb(config, ["shell", "input", "text",
                                     str(directive.arguments.get("text") or "")])
    if directive.action in ("scroll", "swipe"):
        size = services.adb(config, ["shell", "wm", "size"])
        match = re.search(r"(\d+)\s*x\s*(\d+)", str(size.get("output") or ""))
        width, height = ((int(match.group(1)), int(match.group(2)))
                         if match else (1080, 2400))
        direction = str(directive.arguments.get("direction") or "up").lower()
        x = int(directive.arguments.get("x") or width // 2)
        if direction in ("up", "down", "left", "right") and not directive.arguments.get("y1"):
            if direction == "up":
                x1, y1, x2, y2 = x, int(height * 0.75), x, int(height * 0.35)
            elif direction == "down":
                x1, y1, x2, y2 = x, int(height * 0.35), x, int(height * 0.75)
            elif direction == "left":
                x1, y1, x2, y2 = int(width * 0.8), height // 2, int(width * 0.2), height // 2
            else:
                x1, y1, x2, y2 = int(width * 0.2), height // 2, int(width * 0.8), height // 2
        else:
            x1 = int(directive.arguments.get("x1") or 0)
            y1 = int(directive.arguments.get("y1") or 0)
            x2 = int(directive.arguments.get("x2") or x1)
            y2 = int(directive.arguments.get("y2") or y1)
        duration = int(directive.arguments.get("duration") or 400)
        return services.adb(config, ["shell", "input", "swipe",
                                     str(x1), str(y1), str(x2), str(y2),
                                     str(duration)])
    if directive.action == "long_press":
        point = directive.coordinates or (
            int(directive.arguments.get("x") or 0),
            int(directive.arguments.get("y") or 0))
        duration = int(directive.arguments.get("duration") or 800)
        return services.adb(config, ["shell", "input", "swipe",
                                     str(point[0]), str(point[1]),
                                     str(point[0]), str(point[1]), str(duration)])
    if directive.action == "drag":
        return services.adb(config, ["shell", "input", "swipe",
                                     str(directive.arguments.get("x1") or 0),
                                     str(directive.arguments.get("y1") or 0),
                                     str(directive.arguments.get("x2") or 0),
                                     str(directive.arguments.get("y2") or 0),
                                     str(directive.arguments.get("duration") or 600)])
    return {"ok": False, "error": f"unsupported control action: {directive.action}"}


def _android_step_effect(directive: ControlDirective | dict, context: ControlContext,
                         baseline: dict | None) -> bool:
    if isinstance(directive, dict):
        expected = dict(directive.get("expected") or {})
        target = str(directive.get("target") or "")
    else:
        expected = dict(directive.expected)
        target = directive.target
    text = (context.ocr_text + " " + " ".join(
        element.text for element in context.elements)).strip()
    if expected.get("dialog_closed"):
        return bool(text) and not dialog_visible(text)
    if expected.get("screen_changed"):
        before = str((baseline or {}).get("ocr_text") or "")
        if context.activity and context.activity != (baseline or {}).get("activity"):
            return True
        return screen_changed(before, text, target)
    if expected.get("foreground"):
        return str(expected["foreground"]).casefold() in context.activity.casefold()
    return bool(text)


def _android_goal_pending(goal: str, context: ControlContext) -> bool:
    lower = str(goal or "").casefold()
    text = (context.ocr_text + " " + " ".join(
        element.text for element in context.elements)).casefold()
    if any(word in lower for word in ("关闭", "close", "取消")):
        return dialog_visible(text)
    if any(word in lower for word in ("开始游戏", "进入游戏", "start", "play")):
        return "开始游戏" in text or "start" in text
    return False


def _android_element_source(context: ControlContext, target: str) -> str:
    wanted = str(target or "").strip().casefold()
    for element in context.elements:
        if element.text.strip().casefold() == wanted:
            return element.source or "unknown"
    return "unknown"


def _android_control_feedback(services, context: ControlContext,
                              directive: dict, success: bool) -> None:
    calibrator = getattr(services, "calibrator", None)
    target = str(directive.get("target") or "").strip()
    if calibrator is None or not target:
        return
    try:
        calibrator.observe(_android_element_source(context, target),
                           success=success)
    except Exception:
        pass


_START_GOAL_WORDS = ("开始", "进入", "start", "play", "continue", "继续")
_CLOSE_GOAL_WORDS = ("关闭", "取消", "跳过", "close", "cancel", "skip", "dismiss")
_NAV_GOAL_WORDS = ("桌面", "主页", "返回", "后退", "home", "back")


def _android_goal_region(goal: str) -> tuple[float, float, float, float]:
    lower = str(goal or "").casefold()
    if any(word in lower for word in _START_GOAL_WORDS):
        return (0.32, 0.60, 0.68, 0.78)
    if any(word in lower for word in _CLOSE_GOAL_WORDS):
        return (0.18, 0.18, 0.86, 0.82)
    return (0.12, 0.18, 0.88, 0.82)


def _android_region_nodes(services, config, path: str, width: int, height: int,
                         goal: str) -> list[dict]:
    """OCR only the goal region and keep word-level coordinates."""
    if not path or not width or not height:
        return []
    x1, y1, x2, y2 = _android_goal_region(goal)
    key = f"{_screen_digest(path)}:{x1}:{y1}:{x2}:{y2}:{goal}"
    cached = _ANDROID_REGION_CACHE.get(key)
    if cached is not None and time.time() - cached[0] < 30:
        return list(cached[1])
    left, top = int(width * x1), int(height * y1)
    right, bottom = int(width * x2), int(height * y2)
    crop_width, crop_height = max(1, right - left), max(1, bottom - top)
    nodes: list[dict] = []
    try:
        from PIL import Image
        image = Image.open(path)
        crop_path = services.state_dir / f"region-{uuid.uuid4().hex[:10]}.png"
        image.crop((left, top, right, bottom)).save(crop_path)
        prepared, _original_w, _original_h = services.prepare_ocr_image(crop_path)
        prepared_w, prepared_h = crop_width, crop_height
        try:
            with Image.open(prepared) as prepared_image:
                prepared_w, prepared_h = prepared_image.size
        except Exception:
            pass
        raw, _pages = services.deepseek_ocr(
            config, Path(prepared), "rich_layout_recognition",
            timeout=_android_ocr_timeout(config))
        blocks = parse_blocks(raw)
    except Exception:
        return []
    lower_goal = str(goal or "").casefold()
    wanted = [word for word in _START_GOAL_WORDS + _CLOSE_GOAL_WORDS
              if word in lower_goal]
    for index, block in enumerate(blocks[:80]):
        text = str(block.get("text") or "").strip()
        if not text or not any(word in text.casefold() for word in wanted):
            continue
        bx1 = int(block.get("x1") or 0)
        by1 = int(block.get("y1") or 0)
        bx2 = int(block.get("x2") or 0)
        by2 = int(block.get("y2") or 0)
        if bx2 <= bx1 or by2 <= by1:
            continue
        if bx2 <= 1 and by2 <= 1:
            bx1, by1, bx2, by2 = (int(bx1 * crop_width), int(by1 * crop_height),
                                   int(bx2 * crop_width), int(by2 * crop_height))
        else:
            bx1, by1, bx2, by2 = (int(bx1 * crop_width / prepared_w),
                                   int(by1 * crop_height / prepared_h),
                                   int(bx2 * crop_width / prepared_w),
                                   int(by2 * crop_height / prepared_h))
        sx1, sy1 = left + bx1, top + by1
        sx2, sy2 = left + bx2, top + by2
        nodes.append({
            "ref": f"ocr:region:{index}", "type": "ocr", "text": text,
            "identifier": "", "x": sx1, "y": sy1,
            "width": max(1, sx2 - sx1), "height": max(1, sy2 - sy1),
            "center": [(sx1 + sx2) // 2, (sy1 + sy2) // 2],
            "source": "ocr-region", "confidence": 0.86})
    _ANDROID_REGION_CACHE[key] = (time.time(), list(nodes))
    if len(_ANDROID_REGION_CACHE) > 24:
        for stale in list(_ANDROID_REGION_CACHE)[:-12]:
            _ANDROID_REGION_CACHE.pop(stale, None)
    return nodes


def _android_fast_observe(services, config, device, *, base: dict | None = None,
                          goal: str = "") -> dict:
    if base is not None:
        observation = dict(base)
    else:
        foreground = _android_foreground(services)
        if not foreground.get("package"):
            observation = _mobile_observe(services, config, device, deep=False)
        else:
            data, _error = _android_ui_nodes(services, config)
            nodes = []
            for node in (data or {}).get("nodes") or []:
                center = node.get("center") or [0, 0]
                nodes.append({
                    "ref": "", "type": str(node.get("class") or ""),
                    "text": str(node.get("text") or ""),
                    "identifier": str(node.get("resource_id") or ""),
                    "x": int(center[0]), "y": int(center[1]),
                    "width": 0, "height": 0,
                    "center": [int(center[0]), int(center[1])],
                    "source": "uia",
                    "confidence": 0.9})
            width, height = _mobile_screen_size(services, config, device)
            shot = _android_screenshot(services, config)
            path = str((shot.get("output") or {}).get("path") or "")
            observation = {
                "ok": bool(nodes or path), "device": device,
                "foreground": f"{foreground.get('package', '')}/"
                              f"{foreground.get('activity', '')}",
                "nodes": nodes, "source": "adb",
                "screen": [width, height], "ocr_text": "",
                "ocr_nodes": 0, "a11y_nodes": len(nodes),
                "screenshot": path}
    nodes = list(observation.get("nodes") or [])
    path = str(observation.get("screenshot") or "")
    if not path:
        shot = _android_screenshot(services, config)
        if shot.get("ok"):
            path = str((shot.get("output") or {}).get("path") or "")
            observation["screenshot"] = path
    screen = observation.get("screen") or [0, 0]
    width = int(screen[0] or 0) if screen else 0
    height = int(screen[1] or 0) if len(screen) > 1 else 0
    if path and image_is_blank(path):
        observation["nodes"] = nodes
        return observation
    if any(word in str(goal or "").casefold() for word in _NAV_GOAL_WORDS):
        observation["nodes"] = nodes
        return observation
    if path and width and height:
        digest = _screen_digest(path)
        cached = _ANDROID_ICON_CACHE.get(digest)
        candidates = []
        if cached is not None and time.time() - cached[0] < 30:
            candidates = list(cached[1])
        else:
            has_close = any(str(node.get("text") or "").strip().casefold()
                            in ("x", "×", "✕") for node in nodes)
            if not has_close:
                icon = find_close_icon(path, width, height)
                if icon is not None:
                    candidates.append({
                        "text": "X", "identifier": "close",
                        "center": [icon["x"], icon["y"]],
                        "source": "cv", "confidence": 0.96})
            templates = getattr(services, "icon_templates", None)
            if templates is not None:
                try:
                    for item in templates.candidates(path, width, height):
                        label = str(item.get("label") or "")
                        if not label:
                            continue
                        candidates.append({
                            "text": label, "identifier": label,
                            "center": [int(item.get("x") or 0),
                                       int(item.get("y") or 0)],
                            "source": "icon-template",
                            "confidence": float(item.get("score") or 0.8)})
                except Exception:
                    pass
            _ANDROID_ICON_CACHE[digest] = (time.time(), list(candidates))
            if len(_ANDROID_ICON_CACHE) > 32:
                for key in list(_ANDROID_ICON_CACHE)[:-16]:
                    _ANDROID_ICON_CACHE.pop(key, None)
        lower_goal = str(goal or "").casefold()
        wanted = [word for word in _START_GOAL_WORDS + _CLOSE_GOAL_WORDS
                  if word in lower_goal]
        if wanted and not any(any(word in str(node.get("text") or "").casefold()
                                  for word in wanted) for node in nodes):
            for node in _android_region_nodes(
                    services, config, path, width, height, goal):
                if not any(existing.get("center") == node.get("center")
                           and existing.get("text") == node.get("text")
                           for existing in nodes):
                    nodes.append(node)
        has_close_node = any(any(word in str(node.get("text") or "").casefold()
                                 for word in _CLOSE_GOAL_WORDS) for node in nodes)
        has_start_node = any(any(word in str(node.get("text") or "").casefold()
                                  for word in _START_GOAL_WORDS) for node in nodes)
        if ((any(word in lower_goal for word in _CLOSE_GOAL_WORDS)
             or any(word in lower_goal for word in _START_GOAL_WORDS))
                and not has_close_node and not has_start_node):
            deadline = time.time() + 8
            for word in ("取消", "关闭", "跳过"):
                if time.time() >= deadline:
                    break
                located = _android_locate_label(
                    services, config, {"screenshot": path}, word,
                    deadline=deadline, max_candidates=2)
                if located is not None:
                    nodes.append(located)
                    break
        generic = "" if any(word in lower_goal for word in
                            _CLOSE_GOAL_WORDS + _START_GOAL_WORDS) else \
            _goal_target(services, goal)
        if not generic and not any(word in lower_goal for word in
                                   _CLOSE_GOAL_WORDS + _START_GOAL_WORDS):
            candidate = re.sub(r"^(?:打开|进入|选择|点击|找到|定位|显示|浏览|搜索|播放|听|查看)",
                               "", str(goal or "")).strip()
            if 2 <= len(candidate) <= 12 and " " not in candidate:
                generic = candidate
        if generic and not any(generic.casefold() in str(node.get("text") or "").casefold()
                               for node in nodes):
            located = _android_locate_label(
                services, config, {"screenshot": path}, generic,
                deadline=time.time() + 8, max_candidates=3)
            if located is not None:
                nodes.append(located)
        for item in candidates:
            text = str(item.get("text") or "")
            center = list(item.get("center") or [0, 0])
            if any(node.get("center") == center and
                   str(node.get("text") or "") == text for node in nodes):
                continue
            nodes.append({
                "ref": "icon:" + str(item.get("identifier") or text),
                "type": "icon", "text": text,
                "identifier": str(item.get("identifier") or text),
                "x": center[0] - 24, "y": center[1] - 24,
                "width": 48, "height": 48, "center": center,
                "source": str(item.get("source") or "icon"),
                "confidence": float(item.get("confidence") or 0.8)})
    observation["nodes"] = nodes
    return observation


def _android_fast_after(services, config, device, context: ControlContext) -> ControlContext:
    shot = _android_screenshot(services, config)
    path = str((shot.get("output") or {}).get("path") or "")
    return ControlContext(app=context.app, activity=context.activity,
                          screenshot=path)


def _android_fast_verify(directive: ControlDirective, result: dict,
                         observed: ControlContext,
                         before: ControlContext | None) -> bool:
    if not result.get("ok", "error" not in result):
        return False
    after = str(observed.screenshot or "")
    previous = str(before.screenshot or "") if before is not None else ""
    if not after or not previous:
        return False
    if "foreground" in directive.expected:
        actual = str(result.get("foreground_after") or observed.activity
                     or "").casefold()
        wanted = str(directive.expected.get("foreground") or "").casefold()
        if wanted == "home":
            return bool(actual) and any(word in actual for word in
                                        ("launcher", "home", "桌面"))
        return bool(wanted) and wanted in actual
    if directive.expected.get("dialog_closed"):
        if not has_close_icon(after):
            return True
        return image_diff_ratio(previous, after,
                                region=(0.45, 0.0, 1.0, 0.72)) > 0.06
    return image_diff_ratio(previous, after) > 0.02


def _android_control_task(services, config, device, goal: str, observation: dict,
                          *, max_steps: int = 4, fast: bool = False) -> dict | None:
    context = _android_control_context(services, config, device, goal, observation)
    program = ControlProgramBuilder.build(goal, context)
    if program is not None and program.kind not in ("start", "close"):
        program = None
    app_key = context.app or str(observation.get("foreground") or "android")
    store = getattr(services, "control_sessions", None)
    if store is not None and not (hasattr(store, "find_latest")
                                  and hasattr(store, "save")):
        store = None
    session = None
    recovered = False
    if store is not None:
        try:
            session = store.find_latest(goal=goal, platform="android", app=context.app)
        except Exception:
            session = None
        if session is not None and session.status in ("done", "rolled_back"):
            session = None
        if session is not None:
            recovered = session.resume() or session.index > 0
            if not session.baseline:
                session.baseline = {"app": context.app, "activity": context.activity,
                                    "ocr_text": context.ocr_text[:2000]}
    if session is None and store is not None:
        session = start_session(goal, context.app, "android", [])
        session.baseline = {"app": context.app, "activity": context.activity,
                            "ocr_text": context.ocr_text[:2000]}
    completed = {(str(step.directive.get("id") or ""),
                  str(step.directive.get("target") or ""))
                 for step in (session.steps if session else []) if step.status == "done"}

    memory = getattr(services, "control_memory", None)
    preferences = getattr(services, "preferences", None)
    results: list[dict] = []
    executed_objects: list[ControlDirective] = []
    plan_used: ControlPlan | None = None
    source = "plan"
    finished = False
    start_attempts = 0
    stalled_pages = 0
    for attempt in range(max(1, int(max_steps))):
        decision = program.decide(context, executed_objects) if program else None
        if decision is not None:
            if decision.outcome == "approval":
                if store is not None and session is not None:
                    session.status = "failed"
                    store.save(session)
                return {"ok": False, "status": "approval", "device": device,
                        "app": context.app, "steps": [step for result in results
                                   for step in result.get("steps") or []],
                        "session_id": session.session_id if session else "",
                        "requires_confirmation": True,
                        "error": decision.reason,
                        "observation_after": context.ocr_text[:600]}
            if decision.outcome == "clarify":
                return {"ok": False, "status": "clarification", "device": device,
                        "app": context.app, "steps": [step for result in results
                                   for step in result.get("steps") or []],
                        "session_id": session.session_id if session else "",
                        "requires_confirmation": False,
                        "candidates": list(decision.candidates),
                        "error": decision.reason,
                        "observation_after": context.ocr_text[:600]}
            if decision.outcome == "done":
                if not results:
                    if store is not None and session is not None:
                        session.status = "done"
                        store.save(session)
                    return {"ok": True, "status": "executed", "device": device,
                            "app": context.app, "page_key": context.page_key,
                            "steps": [], "plan": {}, "source": "program",
                            "session_id": session.session_id if session else "",
                            "observation_after": context.ocr_text[:600]}
                finished = True
                break
            if decision.outcome in ("execute", "scroll") and decision.directive:
                plan = ControlPlan(goal, context.app, "execute",
                                   (decision.directive,), "条件控制程序")
            else:
                plan = RuleControlPlanner(preferences=preferences).plan(goal, context)
        else:
            plan = RuleControlPlanner(preferences=preferences).plan(goal, context)
            if not plan.directives and getattr(services, "control_planner", None) is not None:
                try:
                    plan = services.control_planner.plan(goal, context)
                except Exception:
                    pass
        plan = _android_refine_plan(plan, observation)
        if not plan.directives:
            break
        if plan.mode == "guided":
            if store is not None and session is not None:
                try:
                    store.save(session)
                except Exception as error:
                    return {"ok": False, "mode": "guided", "device": device,
                            "app": context.app,
                            "error": f"无法保存 Android 控制会话：{error}",
                            "status": "persistence_failed"}
            return {"ok": True, "mode": "guided", "device": device,
                    "app": context.app, "plan": plan.as_dict(),
                    "session_id": session.session_id if session else "",
                    "steps": []}
        if attempt == 0 and memory is not None:
            try:
                recalled = memory.recall(app=app_key, goal=goal,
                                         width=int((observation.get("screen") or [0, 0])[0] or 0),
                                         height=int((observation.get("screen") or [0, 0, 0])[1] or 0)
                                         if len(observation.get("screen") or []) > 1 else 0)
                if recalled is None:
                    recalled = memory.recall_similar(
                        goal=goal,
                        width=int((observation.get("screen") or [0, 0])[0] or 0),
                        height=int((observation.get("screen") or [0, 0, 0])[1] or 0)
                        if len(observation.get("screen") or []) > 1 else 0)
                if recalled is None and memory is not None:
                    recalled = memory.recall_any(
                        goal=goal,
                        width=int((observation.get("screen") or [0, 0])[0] or 0),
                        height=int((observation.get("screen") or [0, 0, 0])[1] or 0)
                        if len(observation.get("screen") or []) > 1 else 0)
                if recalled is None and getattr(services, "skills", None) is not None:
                    try:
                        skill = services.skills.recall(goal, app_key)
                        recalled = skill.plan(goal) if skill is not None else None
                    except Exception:
                        recalled = None
                if recalled is not None:
                    recalled = reground_plan(recalled, context)
                if recalled is not None:
                    plan = recalled
                    source = "memory"
            except Exception:
                pass
        directive = None
        for candidate in plan.directives:
            key = (candidate.id, candidate.target)
            if key not in completed:
                directive = candidate
                break
        if directive is None:
            break
        goal_is_start_guard = any(word in str(goal or "").casefold()
                                  for word in _START_GOAL_WORDS)
        if goal_is_start_guard and start_attempts:
            blocked = directive.id in ("close", "clear_blocker", "start")
            if blocked:
                if store is not None and session is not None:
                    session.status = "failed"
                    store.save(session)
                return {"ok": False, "status": "approval", "device": device,
                        "app": context.app, "steps": [step for result in results
                                   for step in result.get("steps") or []],
                        "plan": plan.as_dict(),
                        "session_id": session.session_id if session else "",
                        "requires_confirmation": True,
                        "error": "开始游戏后出现了需要确认的弹窗，请先处理下载/更新提示",
                        "observation_after": context.ocr_text[:600]}
        plan_used = plan
        if fast:
            def observe():
                return _android_fast_after(services, config, device, context)
            executor = ControlExecutor(
                execute=lambda item: _android_control_action(services, config, item),
                observe=observe, verify=_android_fast_verify)
        else:
            executor = ControlExecutor(
                execute=lambda item: _android_control_action(services, config, item),
                observe=lambda: ControlContext(
                    app=context.app, activity=context.activity,
                    ocr_text=_android_text_after(services, config)))
        outcome = executor.run(
            ControlPlan(plan.goal, plan.app, "execute", (directive,), plan.rationale),
            context)
        if not outcome.get("ok"):
            if outcome.get("status") in ("approval", "denied"):
                if store is not None and session is not None:
                    session.record_failure(str(outcome.get("error") or ""),
                                           directive.as_dict())
                    store.save(session)
                outcome.update({"device": device, "app": context.app,
                                "plan": plan.as_dict(), "session_id":
                                session.session_id if session else ""})
                return outcome
            if source == "memory" and memory is not None:
                try:
                    memory.penalize(
                        app=app_key, goal=goal,
                        width=int((observation.get("screen") or [0, 0])[0] or 0),
                        height=int((observation.get("screen") or [0, 0, 0])[1] or 0)
                        if len(observation.get("screen") or []) > 1 else 0)
                except Exception:
                    pass
                source = "plan"
            if attempt + 1 < max_steps:
                fresh = (_android_fast_observe(services, config, device, goal=goal)
                         if fast else _mobile_observe(services, config, device, deep=True))
                if fresh.get("ok"):
                    observation = fresh
                    context = _android_control_context(
                        services, config, device, goal, observation)
                    continue
            if store is not None and session is not None:
                session.record_failure(str(outcome.get("error") or ""),
                                       directive.as_dict())
                store.save(session)
            outcome.update({"device": device, "app": context.app,
                            "plan": plan.as_dict(),
                            "session_id": session.session_id if session else "",
                            "recovery": "retry"})
            return outcome
        verified = dict((outcome.get("steps") or [{}])[0].get("directive") or {})
        completed.add((str(verified.get("id") or directive.id),
                       str(verified.get("target") or directive.target)))
        executed_objects.append(directive)
        if verified.get("id") == "start":
            start_attempts += 1
        results.append(outcome)
        if store is not None and session is not None:
            session.record_done(verified, (outcome.get("steps") or [{}])[0].get("result") or {})
            store.save(session)
        _android_control_feedback(services, context, verified, True)
        target = str(verified.get("target") or "")
        source_name = _android_element_source(context, target)
        templates = getattr(services, "icon_templates", None)
        coordinates = verified.get("coordinates") or []
        if (templates is not None and observation.get("screenshot")
                and len(coordinates) == 2
                and source_name in ("cv", "icon-template")):
            try:
                label = "close" if target.strip().casefold() in ("x", "×", "✕") \
                    else (target or str(verified.get("id") or "icon"))
                templates.remember(label, str(observation.get("screenshot")),
                                   center=(int(coordinates[0]), int(coordinates[1])))
            except Exception:
                pass
        if preferences is not None and target:
            try:
                preferences.observe("control", "close" if verified.get("id") in
                                    ("close", "clear_blocker") else goal,
                                    target, weight=1.0)
            except Exception:
                pass
        goal_is_close = any(word in str(goal or "").casefold()
                            for word in _CLOSE_GOAL_WORDS)
        goal_is_start = any(word in str(goal or "").casefold()
                            for word in _START_GOAL_WORDS)
        if fast and ((
                goal_is_close and verified.get("id") in ("close", "clear_blocker")) or (
                not goal_is_start and not goal_is_close
                and verified.get("id") in ("close", "clear_blocker")
                and not _android_goal_pending(goal, context))):
            finished = True
            break
        if fast and verified.get("id") == "start":
            time.sleep(1.5)
        fresh = (_android_fast_observe(services, config, device, goal=goal)
                 if fast else _mobile_observe(services, config, device, deep=True))
        if not fresh.get("ok"):
            break
        previous_page = context.page_key
        observation = fresh
        context = _android_control_context(services, config, device, goal, observation)
        expects_change = bool((verified.get("expected") or {}).get("screen_changed"))
        if (expects_change and previous_page and context.page_key == previous_page):
            stalled_pages += 1
            if stalled_pages >= 2:
                return {"ok": False, "status": "clarification", "device": device,
                        "app": context.app, "page_key": context.page_key,
                        "steps": [step for result in results
                                  for step in result.get("steps") or []],
                        "session_id": session.session_id if session else "",
                        "candidates": [str(item.get("text") or "")
                                       for item in (observation.get("nodes") or [])[:8]],
                        "error": "连续操作后界面状态没有变化，已停止重复点击",
                        "observation_after": context.ocr_text[:600]}
        else:
            stalled_pages = 0
    if not results:
        return None
    pending = bool(results) and not finished and _android_goal_pending(goal, context)
    if store is not None and session is not None:
        session.status = "failed" if pending else ("done" if results else session.status)
        store.save(session)
        if session.status == "done" and getattr(services, "skills", None) is not None:
            try:
                services.skills.learn(session)
            except Exception:
                pass
    if memory is not None and len(executed_objects) == 1 and not pending:
        try:
            memory.remember(app=app_key, goal=goal,
                            width=int((observation.get("screen") or [0, 0])[0] or 0),
                            height=int((observation.get("screen") or [0, 0, 0])[1] or 0)
                            if len(observation.get("screen") or []) > 1 else 0,
                            plan=ControlPlan(goal, context.app, "execute",
                                             tuple(executed_objects), "已验证的控制计划"))
        except Exception:
            pass
    steps = [step for result in results for step in result.get("steps") or []]
    return {"ok": bool(results) and not pending,
            "status": "partial" if pending else "executed",
            "mode": "execute", "device": device,
            "app": context.app, "page_key": context.page_key,
            "steps": steps,
            "plan": plan_used.as_dict() if plan_used else {},
            "session_id": session.session_id if session else "",
            "source": source, "perception": "fast" if fast else "deep",
            "recovered": recovered,
            "recovery": "retry" if pending else "",
            "observation_after": context.ocr_text[:600]}

def _android_app_task_bound(services, config, device, goal, *, max_steps, confirm):
    observation = _mobile_observe(services, config, device, deep=False)
    package = SETTINGS_PACKAGE if matches_battery_goal(goal) else _android_package_for(services, goal)
    execution = _ANDROID_EXECUTION.get()
    execution.expected_package = package or ""
    # Launch the named app generically.  Do not require a pre-registered skill.
    if package:
        if not _android_foreground_has(services, observation, package):
            launched = _mobile_execute_step(services, config, device,
                                            {"action": "launch", "app": package}, observation)
            if not launched.get("ok"):
                return launched
            observation = _mobile_observe(services, config, device, deep=False)
            if not _android_foreground_has(services, observation, package):
                return {**tool_error("Android 未到达目标应用"), "uncertain": True,
                        "device": device, "app": package}
        if _simple_open_goal(services, goal) and not matches_battery_goal(goal):
            return {"ok": True, "device": device, "app": package,
                    "steps": [{"action": "launch", "app": package}],
                    "observation": observation}
    if not _simple_open_goal(services, goal):
        fast_observation = _android_fast_observe(
            services, config, device, base=observation, goal=goal)
        control = _android_control_task(
            services, config, device, goal, fast_observation,
            max_steps=min(4, max(1, max_steps)), fast=True)
        if control is not None and (control.get("ok") or control.get("status") in
                                    ("approval", "denied")):
            return control
        if any(word in str(goal or "").casefold() for word in
               _NAV_GOAL_WORDS):
            return control or {"ok": False, "error": "导航目标未通过验证",
                               "device": device}
        observation = _mobile_observe(services, config, device)
        control = _android_control_task(services, config, device, goal, observation,
                                        max_steps=min(4, max(1, max_steps)))
        if control is not None:
            return control
    if (mapped := _battery_route(services, config, device, goal, observation)) is not None:
        return mapped
    observation, dismissed = _android_dismiss_overlay(services, config, device, observation)
    if not _android_actionable(services, observation) and not _vision_reachable(services, config):
        return {"ok": False, "perception_blocked": True,
                "error": "当前界面无法读取可点击控件，且视觉模型不可用，无法安全操作",
                "device": device, "app": package or "", "steps": [],
                "observation": observation}
    history: list[dict] = []
    if dismissed:
        history.append(dismissed)
    completed = False
    initial_media = _android_media_state(services, config)
    media = initial_media
    search_attempted = False
    result_attempted = False
    try:
        timeout = max(20, min(180, int(config.get("app_task_timeout", 90))))
    except (TypeError, ValueError):
        timeout = 90
    try:
        wait_budget = max(4, min(30, int(config.get("app_task_wait_budget", 15))))
    except (TypeError, ValueError):
        wait_budget = 15
    deadline = time.time() + timeout
    waited = 0.0
    for _step in range(max(1, min(16, int(max_steps)))):
        execution.check_stop()
        if time.time() >= deadline:
            return {"ok": False, "timeout": True,
                    "error": f"应用操作超时（{timeout}s），未能验证目标是否完成",
                    "device": device, "app": package or "", "steps": history,
                    "observation": observation}
        # Do not keep operating a different app after a BACK press closed the
        # target app. A tap may intentionally launch an external viewer/player,
        # so only recover after back/dismiss navigation, not every app switch.
        if package and not _android_foreground_has(services, observation, package):
            last = history[-1] if history else {}
            left_by_back = (
                str(last.get("action") or "") in ("back_from_overlay", "relaunch_target")
                or (str(last.get("action") or "") == "button"
                    and str(last.get("button") or "").upper() == "BACK")
            )
            if not history or left_by_back:
                launched = _mobile_execute_step(services, config, device,
                                                {"action": "launch", "app": package}, observation)
                if not launched.get("ok"):
                    return launched
                observation = _mobile_observe(services, config, device)
                observation, dismissed = _android_dismiss_overlay(services, config, device, observation)
                history.append({"action": "relaunch_target", "app": package,
                                "result": "ok"})
                continue
        # Startup/splash/WebView screens can expose almost no semantics. Wait
        # and re-observe instead of inventing a tap on an invisible control.
        if len(observation.get("nodes") or []) < 5 \
                and not str(observation.get("ocr_text") or "").strip():
            time.sleep(1.0)
            observation = _mobile_observe(services, config, device)
            if time.time() >= deadline:
                return {"ok": False, "timeout": True,
                        "error": f"应用操作超时（{timeout}s），界面始终无可操作控件",
                        "device": device, "app": package or "", "steps": history,
                        "observation": observation}
            observation, dismissed = _android_dismiss_overlay(services, config, device, observation)
            if dismissed:
                history.append(dismissed)
            if len(observation.get("nodes") or []) < 5 \
                    and not str(observation.get("ocr_text") or "").strip():
                continue
        # Generic search affordance: use the same pattern for every app.
        if not search_attempted:
            search_obs, search_steps = _android_search_flow(services, config, device, goal, observation)
            if search_steps:
                history.extend(search_steps)
                observation = search_obs
                search_attempted = True
                if not _goal_wants_result(services, goal):
                    query = _goal_query(services, goal)
                    if _observation_contains(services, observation, query):
                        completed = True
                        break
                media = _android_media_state(services, config)
                if re.search(r"播放|听|play|song|歌", goal, re.I) and media.get("playing") and (
                        not initial_media.get("playing")
                        or media.get("title") != initial_media.get("title")) and _media_matches_goal(services, goal, media):
                    completed = True
                    break
                continue
        if search_attempted and not result_attempted and _goal_wants_result(services, goal):
            picked_obs, picked_steps = _android_pick_result(services, config, device, goal, observation)
            result_attempted = True
            if picked_steps:
                history.extend(picked_steps)
                observation = picked_obs
                media = _android_media_state(services, config)
                if re.search(r"播放|听|play|song|歌", goal, re.I) and media.get("playing") and (
                        not initial_media.get("playing")
                        or media.get("title") != initial_media.get("title")) and _media_matches_goal(services, goal, media):
                    completed = True
                    break
                continue
        plan = None
        # Prefer vision when the accessibility tree is sparse or OCR has no
        # usable labels.  This covers image ads, WebViews and custom canvases
        # without adding an app-specific adapter.
        meaningful = [node for node in observation.get("nodes") or [] if _node_label(services, node).strip()]
        if len(observation.get("nodes") or []) < 12 or len(meaningful) < 3:
            plan = _vision_plan(services, config, goal, observation, history, backend="android")
        if plan is None:
            plan = _mobile_semantic_plan(services, config, goal, observation, history)
        if time.time() >= deadline:
            return {"ok": False, "timeout": True,
                    "error": f"应用操作超时（{timeout}s），规划阶段耗时过长",
                    "device": device, "app": package or "", "steps": history,
                    "observation": observation}
        if not isinstance(plan, dict) or plan.get("ok") is False:
            direct_obs, direct_steps = _android_direct_target(services, config, device, goal, observation)
            if direct_steps:
                history.extend(direct_steps)
                observation = direct_obs
                target = _goal_target(services, goal)
                if target and _observation_contains(services, observation, target):
                    completed = True
                    break
                continue
            return tool_error(str((plan or {}).get("error") or "无法生成应用操作计划"))
        action = str(plan.get("action") or "").lower()
        media = _android_media_state(services, config)
        wants_media = bool(re.search(r"播放|听|music|play|song|歌", goal, re.I))
        if plan.get("done") is True or action == "done":
            if wants_media and not _media_matches_goal(services, goal, media):
                plan["done"] = False
                plan["reason"] = "播放尚未被媒体会话确认或与目标不匹配，继续操作"
            elif (_android_goal_verified(services, goal, observation, history)
                  or (wants_media and _media_matches_goal(services, goal, media))):
                plan["result"] = "goal verified by planner"
                history.append(plan)
                completed = True
                break
            else:
                return tool_error("规划器请求结束，但 Android 目标缺少可核验结果")
        if action in ("observe",):
            # Give the UI a moment, then look again; this is useful for loading
            # screens and result pages without inventing a next action.
            time.sleep(1.0)
            observation = _mobile_observe(services, config, device)
            plan["result"] = "observed"
            history.append(plan)
            media = _android_media_state(services, config)
            if wants_media and media.get("playing") and (
                    not initial_media.get("playing")
                    or media.get("title") != initial_media.get("title")) and _media_matches_goal(services, goal, media):
                completed = True
                break
            continue
        # Bound planner-requested waits by the global budget and task deadline.
        if action == "wait":
            try:
                requested = max(0.1, min(10.0, float(plan.get("seconds") or 1.0)))
            except (TypeError, ValueError):
                requested = 1.0
            allowed = min(requested, max(0.0, wait_budget - waited),
                          max(0.0, deadline - time.time() - 0.5))
            if allowed < 0.1:
                return {"ok": False, "timeout": True,
                        "error": "应用操作等待预算耗尽，未能验证目标是否完成",
                        "device": device, "app": package or "", "steps": history,
                        "observation": observation}
            plan["seconds"] = allowed
            waited += allowed
        result = _mobile_execute_step(services, config, device, plan, observation, deadline=deadline)
        if time.time() >= deadline:
            return {"ok": False, "timeout": True,
                    "error": f"应用操作超时（{timeout}s），点击定位耗时过长",
                    "device": device, "app": package or "", "steps": history,
                    "observation": observation}
        plan["result"] = "ok" if result.get("ok") else str(result.get("error") or "failed")
        history.append(plan)
        if not result.get("ok"):
            # A transient missing element is not a reason to abort the whole
            # task; re-observe and let the planner correct itself.
            if action in ("tap", "type", "clear", "button"):
                time.sleep(1.2)
                observation = _mobile_observe(services, config, device)
                continue
            return {"ok": False, "error": result.get("error"), "device": device,
                    "app": package or "", "steps": history, "observation": observation}
        time.sleep(0.6)
        observation = _mobile_observe(services, config, device)
        if time.time() >= deadline:
            return {"ok": False, "timeout": True,
                    "error": f"应用操作超时（{timeout}s），执行阶段耗时过长",
                    "device": device, "app": package or "", "steps": history,
                    "observation": observation}
        # If a new modal appeared after the action, dismiss it generically.
        observation, dismissed = _android_dismiss_overlay(services, config, device, observation)
        if dismissed:
            history.append(dismissed)
        if _android_install_succeeded(services, goal, history, observation):
            completed = True
            break
        if _android_goal_verified(services, goal, observation, history):
            completed = True
            break
        media = _android_media_state(services, config)
        if wants_media and media.get("playing"):
            # Do not mistake audio that was already playing before the task
            # for a successful result.
            if (not initial_media.get("playing") or media.get("title") != initial_media.get("title")) \
                    and _media_matches_goal(services, goal, media):
                completed = True
                break
    final_media = _android_media_state(services, config)
    if not completed and _android_install_succeeded(services, goal, history, observation):
        completed = True
    if not completed and _android_goal_verified(services, goal, observation, history):
        completed = True
    if not completed and re.search(r"播放|听|music|play|song|歌", goal, re.I) \
            and final_media.get("playing") \
            and (not initial_media.get("playing")
                 or final_media.get("title") != initial_media.get("title")) \
            and _media_matches_goal(services, goal, final_media):
        completed = True
    return {"ok": completed, "device": device, "app": package or "",
            "steps": history, "observation": observation,
            "media": final_media, "initial_media": initial_media}

def _desktop_app_task(services: AndroidOperatorServices, config: dict, goal: str, *, max_steps: int = 10,
                      confirm: bool = False) -> dict:
    """Generic observe/plan/act loop for desktop apps.

    It has no app-specific branches.  WPS still has its richer document
    semantic surface; this path is for ordinary GUI apps.
    """
    url_match = re.search(r"https?://[^\s，。；;]+", goal, re.I)
    if url_match and any(word in goal.casefold() for word in
                         ("打开", "访问", "浏览", "open", "browse", "visit")):
        opened = services.execute_tool("open_url", {"url": url_match.group(0)},
                                       services.load_config())
        return {"ok": bool(opened.get("ok")), "backend": "desktop",
                "steps": [{"action": "open_url", "url": url_match.group(0),
                           "result": "ok" if opened.get("ok") else
                           str(opened.get("error") or "failed")}],
                **({} if opened.get("ok") else {"error": opened.get("error")})}
    match = re.search(r"(?:打开|启动|运行|open|launch|run)\s*([^\s，。,.;；]{1,40})", goal, re.I)
    wanted = (match.group(1) if match else "").strip()
    app = services.desktop_app_for(goal) or (services.find_installed_app(wanted) if wanted else None)
    if app and str(app.get("id") or "").startswith("droidloom-"):
        return _android_app_task(services, config, goal, max_steps=max_steps)
    steps: list[dict] = []
    window = None
    if app:
        # Reuse an already-open window instead of spawning a duplicate.
        window = services.desktop_window_for(config, app)
        if window:
            services.niri_action(["focus-window", "--id", str(window.get("id"))], config)
            steps.append({"action": "focus", "window": window.get("id")})
            time.sleep(0.4)
        else:
            launch = services.niri_action(["spawn", "--", "gtk-launch", app["id"]], config)
            steps.append({"action": "launch", "app": app.get("name") or wanted,
                          "result": "ok" if launch.get("ok") else str(launch.get("error") or "failed")})
            if not launch.get("ok"):
                return {"ok": False, "backend": "desktop", "error": "无法启动应用",
                        "steps": steps}
            for _ in range(14):
                time.sleep(0.5)
                window = services.desktop_window_for(config, app)
                if window:
                    break
            if window:
                services.niri_action(["focus-window", "--id", str(window.get("id"))], config)
                steps.append({"action": "focus", "window": window.get("id")})
                time.sleep(0.5)
    if app and not window:
        return {"ok": False, "backend": "desktop", "app": app.get("name") or wanted,
                "error": "目标应用没有出现窗口，可能安装损坏或启动失败",
                "steps": steps}
    if app and window and _simple_open_goal(services, goal):
        return {"ok": True, "backend": "desktop", "app": app.get("name") or wanted,
                "steps": steps, "observation": {"window": {
                    "id": window.get("id"), "app_id": window.get("app_id"),
                    "title": window.get("title")}}}
    if app and window:
        message_result = services.desktop_message_flow(config, app, goal, confirm=confirm)
        if message_result is not None:
            return message_result
    observation = services.desktop_observe(config)
    # Universal browser search affordance: Ctrl+L + URL + Enter. This is a
    # browser-class operation, not a per-site or per-app recipe.
    query = _goal_query(services, goal)
    app_id = str((app or {}).get("id") or "").lower()
    is_browser = any(token in app_id for token in ("chrome", "chromium", "firefox", "browser"))
    if query and is_browser:
        url = "https://www.google.com/search?q=" + urllib.parse.quote(query)
        services.send_key(config, "l", ("ctrl",))
        time.sleep(0.2)
        typed = services.desktop_type_text(config, url)
        services.send_key(config, "Return")
        time.sleep(3.0)
        observation = services.desktop_observe(config)
        steps.append({"action": "type", "text": url,
                      "result": "ok" if typed.get("ok") else str(typed.get("error") or "failed")})
        if services.desktop_goal_verified(config, app, goal, observation):
            return {"ok": True, "backend": "desktop",
                    "app": app.get("name") if app else wanted,
                    "steps": steps, "observation": observation}
    completed = False
    for _step in range(max(1, min(12, int(max_steps)))):
        plan = None
        if not str(observation.get("ocr_text") or "").strip():
            plan = _vision_plan(services, config, goal, observation, steps, backend="desktop")
        if plan is None:
            plan = services.desktop_semantic_plan(config, goal, observation, steps)
        if not isinstance(plan, dict) or plan.get("ok") is False:
            return tool_error(str((plan or {}).get("error") or "无法生成桌面操作计划"))
        action = str(plan.get("action") or "").lower()
        if plan.get("done") is True or action == "done":
            if app and not services.desktop_focus_is_app(config, app):
                # A model can mistake an unrelated foreground window for the
                # requested app. Re-focus the target and observe instead.
                window = services.desktop_window_for(config, app)
                if window:
                    services.niri_action(["focus-window", "--id", str(window.get("id"))], config)
                    time.sleep(0.5)
                steps.append(plan)
                observation = services.desktop_observe(config)
                continue
            if query and is_browser and not services.desktop_goal_verified(config, app, goal, observation):
                plan["done"] = False
                plan["reason"] = "URL/title does not yet show the requested search query"
                steps.append(plan)
                observation = services.desktop_observe(config)
                continue
            plan["result"] = "goal verified by planner"
            steps.append(plan)
            completed = True
            break
        result: dict
        if action == "key":
            key = str(plan.get("key") or "").strip()
            mods = tuple(str(item).lower() for item in (plan.get("modifiers") or [])
                         if str(item).lower() in ("ctrl", "shift", "alt", "super", "meta"))
            if not key:
                result = tool_error("缺少按键")
            else:
                result = services.send_key(config, key, mods)
        elif action == "type":
            text = str(plan.get("text") or "")
            result = services.desktop_type_text(config, text) if text else tool_error("缺少文本")
        elif action == "click":
            try:
                x, y = int(plan.get("x")), int(plan.get("y"))
            except (TypeError, ValueError):
                result = tool_error("缺少有效坐标")
            else:
                geometry = observation.get("geometry") if isinstance(observation, dict) else {}
                if isinstance(geometry, dict):
                    x += int(geometry.get("x") or 0)
                    y += int(geometry.get("y") or 0)
                result = services.desktop_click(config, x, y)
        elif action == "wait":
            try:
                delay = max(0.2, min(10.0, float(plan.get("seconds") or 1.0)))
            except (TypeError, ValueError):
                delay = 1.0
            time.sleep(delay)
            result = {"ok": True, "output": "waited"}
        else:
            result = {"ok": True, "output": "observed"}
        plan["result"] = "ok" if result.get("ok") else str(result.get("error") or "failed")
        steps.append(plan)
        if not result.get("ok"):
            # Non-fatal for missing pointer backend; keep the loop alive so the
            # planner can fall back to keyboard navigation.
            time.sleep(0.8)
        observation = services.desktop_observe(config)
        if services.desktop_goal_verified(config, app, goal, observation):
            completed = True
            break
    return {"ok": completed, "backend": "desktop",
            "app": app.get("name") if app else wanted,
            "steps": steps, "observation": observation}

def _app_task_backend(services: AndroidOperatorServices, goal: str, backend: str) -> str:
    backend = str(backend or "auto").strip().lower()
    if backend in ("", "auto"):
        if (re.search(r"安卓|手机|平板|android|droidloom", goal, re.I)
                or _android_package_for(services, goal)):
            return "android"
        installed = services.desktop_app_for(goal)
        return ("android" if installed and str(installed.get("id") or "").startswith("droidloom-")
                else "desktop")
    return "android" if backend == "android" else "desktop"


def _app_task(services: AndroidOperatorServices, config: dict, goal: str, *, backend: str = "auto",
              max_steps: int = 8, confirm: bool = False) -> dict:
    goal = str(goal or "").strip()
    if services.app_risk_words.search(goal) and not confirm:
        return {"ok": False, "requires_confirmation": True,
                "error": "该操作涉及发送消息/支付/删除等高风险动作，需要用户明确确认后执行",
                "goal": goal, "backend": backend}
    if _app_task_backend(services, goal, backend) == "android":
        return _android_app_task(services, config, goal, max_steps=max_steps, confirm=confirm)
    return _desktop_app_task(services, config, goal, max_steps=max_steps, confirm=confirm)

def _android_screenshot(services: AndroidOperatorServices, config: dict) -> dict:
    serial = services.android_serial(config)
    if not serial:
        return tool_error("没有可用的 ADB Android 设备")
    services.state_dir.mkdir(parents=True, exist_ok=True)
    path = services.state_dir / f"android-{uuid.uuid4().hex[:12]}.png"
    try:
        completed = subprocess.run(["adb", "-s", serial, "exec-out", "screencap", "-p"],
                                   capture_output=True, timeout=30, env=os.environ.copy())
    except Exception as error:
        return tool_error(str(error))
    if completed.returncode != 0 or not completed.stdout:
        return tool_error((completed.stderr or b"Android screenshot failed").decode("utf-8", "replace"))
    path.write_bytes(completed.stdout)
    os.chmod(path, 0o600)
    return {"ok": True, "output": {"path": str(path), "bytes": len(completed.stdout)}}


_GOAL_QUERY = re.compile(
    r"(?:搜索|搜一下|搜搜|搜|查找|查一下|播放|听|放|"
    r"play|search|find)\s*"
    r"([^\s，。,.;；并]{1,40}?)(?:的歌|歌曲|的音乐|音乐|并|$)", re.I)
_GOAL_TARGET = re.compile(
    r"(?:查看|打开|进入|选择|点击|找到|定位|显示|浏览|搜索|播放|听)\s*"
    r"([^\s，。,.;；]{1,30})", re.I)

def _mobile_device(services: AndroidOperatorServices, config: dict) -> str:
    cc = config.get("computer_control")
    explicit = str(cc.get("adb_serial") or "").strip() if isinstance(cc, dict) else ""
    if explicit:
        return explicit
    local = services.android_serial(config)
    if local:
        return local
    result = _mobile_mcp_call(services, "mobile_list_available_devices", {})
    if result.get("ok"):
        raw = str(result.get("output") or "")
        start = raw.find("[")
        if start >= 0:
            try:
                values = json.loads(raw[start:raw.rfind("]") + 1])
                devices = [str(item["id"]) for item in values
                           if isinstance(item, dict) and item.get("id")
                           and item.get("state") in (None, "online")] if isinstance(values, list) else []
                if len(devices) == 1:
                    return devices[0]
                # Multiple MCP entries are ambiguous; prefer the configured
                # ADB serial or the local adb device list below.
            except ValueError:
                pass
    return services.android_serial(config)

def _node_label(services: AndroidOperatorServices, node: dict) -> str:
    return " ".join(str(node.get(key) or "") for key in ("text", "identifier", "type"))

def _mobile_screen_size(services: AndroidOperatorServices, config: dict, device: str) -> tuple[int, int]:
    try:
        result = _mobile_mcp_call(services, "mobile_get_screen_size", {"device": device})
        text = str(result.get("output") or "") if result.get("ok") else ""
        nums = re.findall(r"\d+", text)
        if len(nums) >= 2:
            return int(nums[0]), int(nums[1])
    except Exception:
        pass
    result = services.adb(config, ["shell", "wm", "size"])
    text = str(result.get("output") or "") if result.get("ok") else ""
    match = re.search(r"(\d+)\s*x\s*(\d+)", text)
    if match:
        return int(match.group(1)), int(match.group(2))
    return 3048, 2032

def _mobile_observe(services: AndroidOperatorServices, config: dict, device: str,
                   *, deep: bool = True) -> dict:
    foreground = _mobile_mcp_call(services, "mobile_get_foreground_app", {"device": device})
    elements = _mobile_mcp_call(services, "mobile_list_elements_on_screen",
                                {"device": device, "format": "json"})
    nodes = []
    if elements.get("ok"):
        raw = str(elements.get("output") or "")
        start = raw.find("[")
        if start >= 0:
            try:
                values = json.loads(raw[start:raw.rfind("]") + 1])
                for item in values if isinstance(values, list) else []:
                    if not isinstance(item, dict):
                        continue
                    coords = item.get("coordinates") or {}
                    nodes.append({
                        "ref": str(item.get("ref") or ""),
                        "type": str(item.get("type") or ""),
                        "text": str(item.get("text") or ""),
                        "identifier": str(item.get("identifier") or ""),
                        "x": int(coords.get("x") or 0),
                        "y": int(coords.get("y") or 0),
                        "width": int(coords.get("width") or 0),
                        "height": int(coords.get("height") or 0),
                        "center": [int(coords.get("x") or 0) + int(coords.get("width") or 0) // 2,
                                   int(coords.get("y") or 0) + int(coords.get("height") or 0) // 2],
                    })
            except ValueError:
                pass
    if not nodes:
        data, _ = _android_ui_nodes(services, config)
        if data:
            nodes = [{"ref": "", "type": str(n.get("class") or ""),
                      "text": str(n.get("text") or ""), "identifier": str(n.get("resource_id") or ""),
                      "x": (n.get("center") or [0, 0])[0], "y": (n.get("center") or [0, 0])[1],
                      "width": 0, "height": 0, "center": n.get("center")}
                     for n in data.get("nodes", [])]
    width, height = _mobile_screen_size(services, config, device)
    a11y_nodes = len(nodes)
    text_nodes = [node for node in nodes if _node_label(services, node).strip()]
    ocr_nodes: list[dict] = []
    ocr_text = ""
    # WebViews, splash screens, games and custom-drawn apps often expose only
    # one or two accessibility nodes.  Read those pixels generically instead
    # of adding an app-specific adapter.
    if deep and (len(nodes) < 8 or len(text_nodes) < 3):
        ocr_nodes, ocr_text, screenshot = _android_ocr_nodes(services, config, width, height)
        nodes.extend(ocr_nodes)
    else:
        screenshot = ""
    output = str(foreground.get("output") or "") if foreground.get("ok") else ""
    execution = _ANDROID_EXECUTION.get()
    if execution and execution.device == device:
        execution.scene = _activity(output) if output else execution.foreground()
        execution.controls_digest = _controls_digest(elements)
        if not output and execution.scene[0]:
            output = "/".join(filter(None, execution.scene))
    return {"ok": bool(nodes or output), "device": device, "foreground": output,
            "nodes": nodes, "source": "mobile-mcp" if elements.get("ok") else "adb",
            "screen": [width, height], "ocr_text": ocr_text,
            "ocr_nodes": len(ocr_nodes), "a11y_nodes": a11y_nodes,
            "screenshot": screenshot}

def _vision_plan(services: AndroidOperatorServices, config: dict, goal: str, observation: dict,
                 history: list[dict] | None = None, *, backend: str = "android") -> dict | None:
    """Ask the configured vision model for a structured next UI action.

    The vision model is optional: when `vision.enabled` is false or the
    endpoint has no image capability, callers continue with the text-only
    accessibility/OCR planner.  The prompt is app-agnostic.
    """
    try:
        provider = services.vision_provider()
    except Exception:
        return None
    if provider is None:
        return None
    try:
        caps = provider.capabilities()
    except Exception:
        return None
    if not getattr(caps, "vision", False):
        return None
    path = str(observation.get("screenshot") or "")
    if not path:
        shot = _android_screenshot(services, config) if backend == "android" else services.screen_capture().capture(
            "", label="app-operator")
        path = str((shot.get("output") or {}).get("path") if backend == "android"
                   else shot.get("path") or "")
    if not path:
        return None
    try:
        encoded = base64.b64encode(Path(path).read_bytes()).decode("ascii")
    except OSError:
        return None
    mime = mimetypes.guess_type(path)[0] or "image/png"
    history_lines = []
    for item in (history or [])[-8:]:
        if isinstance(item, dict):
            history_lines.append(
                f"- {item.get('action')} {item.get('target_text') or item.get('text') or ''} "
                f"({item.get('result') or ''})")
    if backend == "android":
        schema = (
            "{\"action\":\"tap|type|clear|launch|swipe|button|wait|observe|done\","
            "\"target_text\":\"visible label\",\"x\":0,\"y\":0,"
            "\"text\":\"\",\"app\":\"package or app name\","
            "\"direction\":\"up|down|left|right\","
            "\"button\":\"HOME|BACK|ENTER\",\"done\":false,"
            "\"reason\":\"\"}")
        device_note = ("The screenshot is from an Android device. Coordinates are screenshot "
                       "pixels; screen size is " + str(observation.get("screen") or "") + ".")
        rules = ("Use target_text when you can identify a label; use x/y for image-only controls. "
                 "Tap a search field first, clear old text, type the requested query, press ENTER, "
                 "then select a matching result. Do not set done merely because an app opened.")
    else:
        schema = (
            "{\"action\":\"key|type|click|wait|observe|done\","
            "\"key\":\"a|Return|Escape|Tab\",\"modifiers\":[\"ctrl\"],"
            "\"text\":\"\",\"x\":0,\"y\":0,\"done\":false,"
            "\"reason\":\"\"}")
        device_note = "The screenshot is from a Wayland desktop; coordinates are screen pixels."
        rules = ("Use keyboard shortcuts where possible. Click only visible controls. "
                 "Set done only when the goal is visibly satisfied.")
    prompt = (
        "You are a general-purpose GUI operator. Look at the screenshot and return JSON only, "
        "one next action. Do not assume an app-specific layout.\n"
        "Schema: " + schema + "\n" + device_note + "\n" + rules + "\n"
        "Do not perform payments, orders, sends, deletes or destructive actions without explicit "
        "confirmation; return observe with a reason instead.\n\n"
        "Goal: " + str(goal) + "\n"
        "Visible OCR text:\n" + str(observation.get("ocr_text") or "")[:4000] +
        ("\nRecent actions:\n" + "\n".join(history_lines) if history_lines else ""))
    try:
        reply = provider.complete(ModelRequest(
            messages=[{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url",
                 "image_url": {"url": f"data:{mime};base64,{encoded}"}},
            ]}],
            max_tokens=700, temperature=0.1,
            options={"surface": "app-operator-vision", "thinking": "disabled"}))
    except Exception:
        return None
    raw = str(getattr(reply, "text", "") or "")
    match = re.search(r"\{[\s\S]*\}", raw)
    try:
        plan = json.loads(match.group(0) if match else raw)
    except (ValueError, TypeError):
        return None
    if isinstance(plan, dict):
        plan["vision"] = True
        return plan
    return None

def _mobile_semantic_plan(services: AndroidOperatorServices, config: dict, goal: str, observation: dict,
                          history: list[dict] | None = None) -> dict:
    """Ask the model for the next generic UI action.

    The model is intentionally given only the visible UI, OCR text and action
    history.  No app-specific flow is injected: the same loop works for music,
    shopping, chat, settings and any other Android app.
    """
    provider = services.surface_provider()
    if provider is None:
        return {"ok": False, "error": "没有可用的模型供应商"}
    apps = services.android_apps()
    app_lines = "\n".join(f"{app['name']} [{app['package']}]" for app in apps[:40])
    node_lines = []
    for node in observation.get("nodes", [])[:140]:
        label = _node_label(services, node).strip()
        if not label:
            continue
        ref = node.get("ref") or ("ocr" + str(node.get("ordinal") or ""))
        node_lines.append(
            f"ref={ref!r} type={node.get('type')!r} text={label!r} "
            f"at={node.get('center')} source={node.get('source') or 'a11y'}")
    history_lines = []
    for item in (history or [])[-8:]:
        if isinstance(item, dict):
            history_lines.append(
                f"- {item.get('action')} {item.get('target_text') or item.get('text') or ''} "
                f"({item.get('result') or ''})")
    prompt = (
        "You are a general-purpose Android app operator. "
        "Return JSON only, exactly one next action.\n"
        "The same policy must work for arbitrary apps; do not assume an app-specific "
        "layout or hard-coded screen. Use only visible accessibility elements or OCR text. "
        "When the accessibility tree is sparse, use OCR candidates (their refs start with 'ocr'); "
        "tap them by target_text or by x/y if needed.\n"
        "Schema: {\"action\":\"tap|type|clear|launch|swipe|button|wait|observe|done\","
        "\"target_ref\":\"@e12\",\"target_text\":\"visible label\","
        "\"x\":0,\"y\":0,\"text\":\"\",\"app\":\"package or app name\","
        "\"direction\":\"up|down|left|right\",\"button\":\"HOME|BACK|ENTER\","
        "\"submit\":false,\"done\":false,\"reason\":\"\"}\n"
        "Action rules:\n"
        "- tap: choose a visible element (prefer target_ref, otherwise target_text, otherwise x/y).\n"
        "- type: type text into the currently focused field. Use clear first when the field "
        "already contains an old query; never assume the field is empty.\n"
        "- clear: clear the focused text field.\n"
        "- button ENTER: submit a search or confirm an input method action.\n"
        "- swipe: scroll to reveal more content.\n"
        "- launch: only when the requested app is not foreground.\n"
        "- done: only when the goal is visibly satisfied. Do not set done merely because "
        "an app was opened or a field was filled. If not sure, take another observation/action.\n"
        "Risk: do not perform payments, orders, transfers, sends, deletes or destructive "
        "actions without explicit user confirmation; return observe with a reason in that case.\n\n"
        "Goal: " + str(goal) + "\n\n"
        "Foreground: " + str(observation.get("foreground") or "") + "\n"
        "Screen: " + str(observation.get("screen") or "") + "\n"
        "Installed apps:\n" + app_lines + "\n"
        "Visible elements:\n" + "\n".join(node_lines) +
        (("\nOCR text:\n" + str(observation.get("ocr_text") or "")[:5000])
         if observation.get("ocr_text") else "") +
        ("\nRecent actions:\n" + "\n".join(history_lines) if history_lines else ""))
    try:
        reply = provider.complete(ModelRequest(
            messages=[{"role": "user", "content": prompt}],
            system="General Android UI operator. Answer with one JSON object only. Answer in the user's language for reason.",
            max_tokens=600, temperature=0.1,
            options={"surface": "app-operator", "thinking": "disabled"}))
    except Exception as error:
        return {"ok": False, "error": str(error)}
    raw = str(getattr(reply, "text", "") or "")
    match = re.search(r"\{[\s\S]*\}", raw)
    try:
        return json.loads(match.group(0) if match else raw)
    except (ValueError, TypeError):
        return {"ok": False, "error": "无法解析应用操作计划"}

def _mobile_find_node(services: AndroidOperatorServices, nodes: list[dict], ref: str = "", text: str = "") -> dict | None:
    ref = str(ref or "").strip()
    needle = str(text or "").strip().casefold()
    for node in nodes:
        if ref and node.get("ref") == ref:
            return node
    if ref.lower().startswith("ocr"):
        ordinal = ref[3:]
        for node in nodes:
            if str(node.get("ordinal") or "") == ordinal:
                return node
    if needle:
        for node in nodes:
            if needle in _node_label(services, node).casefold():
                return node
    return None

def _mobile_execute_step(services: AndroidOperatorServices, config: dict, device: str, step: dict, observation: dict,
                         deadline: float | None = None) -> dict:
    action = str(step.get("action") or "").lower()
    nodes = observation.get("nodes", [])
    if action in ("observe", "done"):
        return {"ok": True, "executed": action}
    if action == "wait":
        try:
            delay = max(0.1, min(10.0, float(step.get("seconds") or step.get("duration") or 1.0)))
        except (TypeError, ValueError):
            delay = 1.0
        time.sleep(delay)
        return {"ok": True, "executed": "wait", "seconds": delay}
    if action == "clear":
        # Generic text-field clear: put the caret at the end, then delete enough
        # characters to remove a normal search query. This works across apps.
        services.adb(config, ["shell", "input", "keyevent", "123"])
        for _ in range(48):
            services.adb(config, ["shell", "input", "keyevent", "67"])
        return {"ok": True, "executed": "clear"}
    if action == "launch":
        app = str(step.get("app") or "").strip()
        package = _android_package_for(services, app) or app
        if not package:
            return tool_error("没有找到要启动的 Android 应用")
        mcp = _mobile_mcp_call(services, "mobile_launch_app", {"device": device, "packageName": package})
        if mcp.get("ok"):
            return {"ok": True, "executed": "launch", "package": package}
        if not mcp.get("not_dispatched") or mcp.get("uncertain"):
            return mcp
        return services.adb(config, ["shell", "monkey", "-p", package, "-c",
                            "android.intent.category.LAUNCHER", "1"])
    if action == "tap":
        wanted = str(step.get("target_text") or step.get("target") or "")
        node = _mobile_find_node(services, nodes, str(step.get("target_ref") or ""), wanted)
        if not node and wanted:
            node = _android_locate_label(services, config, observation, wanted, deadline=deadline)
        if not node:
            try:
                x = int(step.get("x"))
                y = int(step.get("y"))
            except (TypeError, ValueError):
                return tool_error("没有找到要点击的 Android 控件或坐标")
            width, height = observation.get("screen") or (0, 0)
            if not (0 <= x < width and 0 <= y < height):
                return tool_error("没有找到要点击的 Android 控件或有效坐标")
            mcp = _mobile_mcp_call(services, "mobile_click_on_screen_at_coordinates",
                                   {"device": device, "x": x, "y": y})
            if mcp.get("ok"):
                return {"ok": True, "executed": "tap", "point": [x, y]}
            if not mcp.get("not_dispatched") or mcp.get("uncertain"):
                return mcp
            return services.adb(config, ["shell", "input", "tap", str(x), str(y)])
        if node.get("ref") and not str(node.get("ref")).startswith("ocr"):
            mcp = _mobile_mcp_call(services, "mobile_click_on_screen_at_coordinates",
                                   {"device": device, "ref": node["ref"]})
            if mcp.get("ok"):
                return {"ok": True, "executed": "tap", "node": node}
            if not mcp.get("not_dispatched") or mcp.get("uncertain"):
                return mcp
        point = _node_click_point(services, node) or [step.get("x"), step.get("y")]
        return services.adb(config, ["shell", "input", "tap", str(int(point[0])), str(int(point[1]))])
    if action == "type":
        text = str(step.get("text") or "")
        if not text:
            return tool_error("没有要输入的文本")
        mcp = _mobile_mcp_call(services, "mobile_type_keys", {
            "device": device, "text": text, "submit": bool(step.get("submit"))})
        if mcp.get("ok"):
            return {"ok": True, "executed": "type", "text": text}
        if not mcp.get("not_dispatched") or mcp.get("uncertain"):
            return mcp
        return services.adb(config, ["shell", "input", "text", text.replace(" ", "%s")])
    if action == "swipe":
        direction = str(step.get("direction") or "up").lower()
        mcp = _mobile_mcp_call(services, "mobile_swipe_on_screen",
                               {"device": device, "direction": direction})
        if mcp.get("ok"):
            return {"ok": True, "executed": "swipe", "direction": direction}
        if not mcp.get("not_dispatched") or mcp.get("uncertain"):
            return mcp
        return services.adb(config, ["shell", "input", "swipe",
                            "1500" if direction in ("down", "up") else "300",
                            "1500" if direction == "up" else "600",
                            "1500" if direction in ("down", "up") else "2700",
                            "600" if direction == "up" else "1500", "400"])
    if action == "button":
        button = str(step.get("button") or "BACK").upper()
        mcp = _mobile_mcp_call(services, "mobile_press_button", {"device": device, "button": button})
        if mcp.get("ok"):
            return {"ok": True, "executed": "button", "button": button}
        if not mcp.get("not_dispatched") or mcp.get("uncertain"):
            return mcp
        key = {"HOME": "KEYCODE_HOME", "BACK": "KEYCODE_BACK",
               "ENTER": "KEYCODE_ENTER"}.get(button, button)
        return services.adb(config, ["shell", "input", "keyevent", key])
    return tool_error("不支持的 Android 语义动作")

def _goal_query(services: AndroidOperatorServices, goal: str) -> str:
    """Extract the object of a search/play intent without app-specific rules."""
    match = _GOAL_QUERY.search(str(goal or ""))
    if not match:
        return ""
    value = match.group(1).strip(" 的")
    return value if len(value) >= 1 else ""

def _goal_target(services: AndroidOperatorServices, goal: str) -> str:
    """Extract the last object phrase, e.g. 查看电池 -> 电池."""
    values = _GOAL_TARGET.findall(str(goal or ""))
    if not values:
        return ""
    value = values[-1].strip(" 的")
    value = re.sub(r"(?:页面|界面|文件夹|目录|应用|设置|内容)$", "", value).strip()
    return value if len(value) >= 2 else ""

def _observation_contains(services: AndroidOperatorServices, observation: dict, needle: str) -> bool:
    needle = str(needle or "").strip().casefold()
    if not needle:
        return False
    haystack = " ".join(_node_label(services, node) for node in observation.get("nodes") or [])
    haystack += " " + str(observation.get("ocr_text") or "")
    return needle in haystack.casefold()

def _goal_wants_result(services: AndroidOperatorServices, goal: str) -> bool:
    """Whether the goal asks to open/play/select a result, not just search."""
    match = _GOAL_QUERY.search(str(goal or ""))
    if not match:
        return False
    prefix = str(goal)[:match.start()].casefold()
    suffix = str(goal)[match.end():].casefold()
    if re.search(r"(播放|听|play)\s*$", prefix):
        return True
    return bool(re.search(
        r"(并|然后|再|之后|打开|进入|选择|点击|查看|播放|听|下载|购买|"
        r"open|select|play|watch|buy)", suffix))

def _media_matches_goal(services: AndroidOperatorServices, goal: str, media: dict) -> bool:
    if not media.get("playing"):
        return False
    query = _goal_query(services, goal)
    if not query:
        return True
    haystack = " ".join(str(media.get(key) or "") for key in ("title", "description"))
    return query.casefold() in haystack.casefold()

def _vision_reachable(services: AndroidOperatorServices, config: dict) -> bool:
    """Cheap reachability check for the configured vision endpoint."""
    vision = config.get("vision") if isinstance(config.get("vision"), dict) else {}
    if vision.get("enabled") is not True:
        return False
    base = str(vision.get("base_url") or "")
    if not base:
        return False
    try:
        parsed = urllib.parse.urlparse(base)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except Exception:
        return False

def _simple_open_goal(services: AndroidOperatorServices, goal: str) -> bool:
    text = str(goal or "").strip()
    if _GOAL_QUERY.search(text):
        return False
    if re.search(r"发送|发消息|搜索|查看|输入|点击|打开.{0,8}(?:中|里|的).{0,8}(?:页面|文件|设置)", text):
        return False
    return bool(re.match(r"^(?:打开|启动|运行|open|launch|run)\s*[^，。;,]{1,40}\s*$", text, re.I))

def _node_click_point(services: AndroidOperatorServices, node: dict) -> list[int] | None:
    """Return a sensible click point for an accessibility or OCR node.

    OCR text boxes often span a whole banner, with the actionable word at the
    right edge (e.g. "点击跳转后再浏览5秒 | 跳过").  Bias dismiss-like OCR
    labels to the right edge instead of clicking the middle of the banner.
    """
    center = node.get("center") if isinstance(node, dict) else None
    if not center or len(center) != 2:
        return None
    label = _node_label(services, node)
    if node.get("source") == "ocr" and re.search(
            r"跳过|关闭|skip|close|dismiss|later", label, re.I):
        x = int(node.get("x") or 0) + int(int(node.get("width") or 0) * 0.86)
        return [x, int(center[1])]
    return [int(center[0]), int(center[1])]
