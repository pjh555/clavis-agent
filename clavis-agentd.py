#!/usr/bin/env python3
"""Local Clavis desktop-agent service.

The shell is a native QML layer-shell UI. This small service owns the durable
agent configuration, provider calls and conversation history; it deliberately
does not open a window of its own.

It speaks the OpenAI-compatible Chat Completions protocol and the Responses
protocol, so it can use OpenAI, DeepSeek, or a local gateway.
"""
from __future__ import annotations

import array
import base64
import ctypes
import hashlib
import html
import json
from functools import lru_cache
import queue
import mimetypes
import zipfile
import os
import select
import platform
import re
import signal
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from config_store import ConfigStore, deep_merge, migrate_config

from aif import protocol as aip
from aif.artifacts import ArtifactStore
from aif.platform_tools import emit_tool_output, stream_sink_active
from aif.agents import AgentPluginLoader
from aif.cognitive.base import ModelRequest, ProviderError
from aif.contracts import ApprovalView
from aif.control_memory import ControlMemory
from aif.control_flow import ControlSessionStore, start_session
from aif.preferences import PreferenceStore
from aif.ui_state import UiStateStore, UiStateTracker
from aif.skill_memory import SkillStore
from aif.user_model import UserModel
from aif.control_undo import build_compensation
from aif.terminal.icon_templates import IconTemplateStore
from aif.control import LlmControlPlanner, screen_changed
from aif.calibration import ConfidenceCalibrator
from aif.cognitive.factory import build_provider, provider_kind
from aif.execution import ExecutionCore
from aif.interaction import InteractionRuntime
from aif.memory_tiers import TieredMemory
from aif.memory_hub import MemoryHub
from aif.memory_sync import MemorySync
from aif.memory_vectors import SemanticEmbedding
from aif.observability import PERSISTENCE
from aif.platform import android_operator as _android_ops
from aif.platform.android_operator import AndroidOperatorServices
from aif.platform_tools import (
    ToolServices, execute_tool as _execute_platform_tool,
    parse_tool_arguments as _parse_tool_arguments,
    tool_error as _tool_error,
)
from aif.migrations import run_state_migrations
from aif.net_policy import safe_fetch
from aif.redact import set_level as set_redaction_level
from aif.sandbox import SandboxError, SandboxManager, SandboxUnavailable
from aif.tool_catalog import (
    ToolCatalogServices, tool_specs as _tool_catalog_specs,
)
from aif.terminal import bootstrap as _bootstrap
from aif.terminal.surfaces_composition import SurfaceServices
from aif.terminal.aif_routes import AifRouteDependencies, register_aif_routes
from aif.terminal.execution_routes import (
    ExecutionRouteDependencies, register_execution_routes,
)
from aif.terminal.aif_management_routes import (
    AifManagementDependencies, register_aif_management_routes,
)
from aif.terminal.tool_port import (
    ToolPortDependencies, execute_tool as _tool_port_execute,
    tool_specs as _tool_port_specs,
)
from aif.terminal.agent_routes import (
    AgentRouteDependencies, route_table as _agent_route_table,
)
from aif.terminal.tool_permission_routes import (
    ToolPermissionDependencies, register_tool_permission_routes,
)
from aif.terminal.agent_os_routes import (
    AgentOsRouteDependencies, register_agent_os_routes,
)
from aif.terminal.http_handler import (
    HttpHandlerDependencies, make_http_handler,
)
from aif.terminal.execution_composition import (
    run_device_surface, turn_payload as _turn_payload,
)
from aif.terminal.voice_runtime import VoiceRuntime
from aif.terminal.voice_feedback import VoiceFeedbackStore
from aif.terminal.mcp_runtime import McpRuntime
from aif.terminal.linux_grounding import LinuxGrounding
from aif.terminal.vision_detector import VisionControlDetector
from aif.terminal.vision_grounding import VisionGrounding
from aif.terminal.http_router import HttpRouter, StreamResponse, json_response
from aif.terminal.stream_routes import (
    StreamRouteDependencies, register_stream_routes,
)
from aif.terminal.structured_log import EventLogger
from aif.terminal.surface_routes import (
    SurfaceRouteDependencies, register_surface_routes,
)
from aif.terminal.document_routes import (
    DocumentRouteDependencies, register_document_routes,
)
from aif.terminal.auth import TokenAuth
from aif.terminal.extensions import ExtensionPolicy
from aif.terminal.platform_bridge import PlatformToolBridge
from aif.terminal.retention import prune_state_dir, trim_logs
from aif.terminal.unix_server import peer_uid
from aif.terminal.daemon_server import AgentHttpServer, DaemonServers
from aif.terminal.failure import classify_failure
from aif.terminal.health_probe import probe_platform
from aif.terminal.deepseek_routes import (
    DeepSeekRouteDependencies, register_deepseek_routes,
)
from aif.terminal.lifecycle import Lifecycle
from aif.terminal.runtime import AgentRuntime
from aif.terminal.interaction_routes import (
    InteractionRouteDependencies, register_interaction_routes,
)
from aif.terminal.mcp_routes import McpRouteDependencies, register_mcp_routes
from aif.terminal.misc_routes import MiscRouteDependencies, register_misc_routes
from aif.terminal.transfer_routes import (
    TransferRouteDependencies, register_transfer_routes,
)
from aif.terminal.voice_routes import VoiceRouteDependencies, register_voice_routes
from aif.terminal.http_security import is_trusted_origin
from aif.terminal.system_routes import SystemRouteDependencies, register_system_routes
from aif.proactive import (
    ActionDecision, CompositeObserver, Observation, ProactiveLoop, TriageEngine,
)
from aif.terminal import Application
from aif.protocol import Modality, Task, TaskStatus, TerminalKind, to_jsonable
from aif.runtime import AIFRuntime
from aif.surfaces import (ClipboardAnalyzer, CommandResult, DocumentAnnotator,
                          DocumentCommandService, FileAnalysisService, GuideService,
                          ImageAnalysisService, IntentSuggestionService, ImageEditService,
                          LiveCaptionService, NaturalLanguageSearch,
                          OfficeCollaborationService, ScreenCapture, TextAnalysisService,
                          TranslationService, TransferManager, WritingService, parse_blocks,
                          suggest_actions)
from aif.surfaces.accessibility import available as a11y_available, observe as a11y_observe
from aif.surfaces.action_grammar import parse_intent
from aif.surfaces.action_loop import Step, run as run_action_loop
from aif.surfaces.activity import ActivityRecorder
from aif.surfaces.apps import describe_app, resolve_app
from aif.surfaces.companion import CompanionRuntime
from aif.surfaces.knowledge import UserKnowledgeBase
from aif.surfaces.action_vocabulary import ACTIONS
from aif.surfaces.event_bridge import to_input_event
from aif.surfaces.app_perception import perceive_app
from aif.surfaces.grounding import build_grounding
from aif.surfaces.guide_exec import (key_shortcut, locate_a11y, locate_block,
                                     type_text)
from aif.surfaces.plan_builder import build_plan
from aif.surfaces.recommendation import RecommendationEngine
from aif.surfaces.state_ledger import VerifiedStateLedger

APP = "clavis-agent"
VERSION = "2"
HOST = "127.0.0.1"
PORT = int(os.environ.get("CLAVIS_AGENT_PORT", "8765"))
CONFIG_PATH = Path(os.environ.get("CLAVIS_AGENT_CONFIG", Path.home() / ".config/clavis/agent.json"))
STATE_DIR = Path(os.environ.get("CLAVIS_AGENT_STATE", Path.home() / ".local/state/clavis-agent"))
SESSIONS_DIR = STATE_DIR / "sessions"
MAX_BODY = 64 * 1024 * 1024
MAX_HISTORY = 48
LOCK = threading.RLock()

CONFIG_STORE = ConfigStore(CONFIG_PATH)


def load_config() -> dict:
    return CONFIG_STORE.load()


def save_config(config: dict) -> None:
    CONFIG_STORE.replace(config)
    set_redaction_level(_security_config(config).get("redaction"))


def _security_config(config: dict | None = None) -> dict:
    config = config if isinstance(config, dict) else load_config()
    value = config.get("security")
    return value if isinstance(value, dict) else {}


_API_AUTH = TokenAuth(
    STATE_DIR / "api-token",
    enabled=lambda: bool(_security_config().get("require_token")))


def _unix_socket_path() -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(runtime_dir) if runtime_dir else STATE_DIR
    return base / "clavis-agent.sock"


APP_CACHE_LOCK = threading.RLock()
APP_CACHE = {"time": 0.0, "apps": []}
APP_CACHE_TTL = 15.0


def _desktop_dirs() -> list[Path]:
    data_home = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
    data_dirs = [Path(item) for item in os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share").split(":") if item]
    dirs = [data_home / "applications"] + [item / "applications" for item in data_dirs]
    dirs += [
        Path("/var/lib/flatpak/exports/share/applications"),
        Path.home() / ".local/share/flatpak/exports/share/applications",
        Path("/var/lib/snapd/desktop/applications"),
    ]
    seen = set()
    result = []
    for directory in dirs:
        key = str(directory)
        if key not in seen:
            seen.add(key)
            result.append(directory)
    return result


def _desktop_value(section: dict, key: str) -> str:
    for candidate in (f"{key}[zh_CN]", f"{key}[zh]", f"{key}[en_US]", key):
        value = section.get(candidate)
        if value:
            return value
    return ""


def _parse_desktop_entry(path: Path) -> dict | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    section = {}
    in_desktop = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("["):
            in_desktop = line == "[Desktop Entry]"
            continue
        if not in_desktop or not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        section[key.strip()] = value.strip()
    if section.get("Type", "Application") != "Application":
        return None
    if section.get("Hidden", "false").lower() == "true":
        return None
    if section.get("NoDisplay", "false").lower() == "true":
        return None
    name = _desktop_value(section, "Name").strip()
    exec_line = _desktop_value(section, "Exec").strip()
    if not name or not exec_line:
        return None
    # Strip desktop field codes such as %U, %F, %i, %c; keep the command
    # useful for the fallback spawn path.
    command = re.sub(r"%[a-zA-Z]", "", exec_line).replace("%%", "%").strip()
    return {
        "id": path.name,
        "name": name,
        "command": command,
        "icon": _desktop_value(section, "Icon"),
        "terminal": section.get("Terminal", "false").lower() == "true",
        "startup_wm_class": section.get("StartupWMClass", ""),
        "path": str(path),
    }


def installed_apps() -> list[dict]:
    now = time.monotonic()
    with APP_CACHE_LOCK:
        if now - APP_CACHE["time"] < APP_CACHE_TTL and APP_CACHE["apps"]:
            return [dict(item) for item in APP_CACHE["apps"]]
        apps = []
        seen = set()
        for directory in _desktop_dirs():
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.desktop")):
                entry = _parse_desktop_entry(path)
                if not entry:
                    continue
                key = (entry["id"], entry["name"], entry["command"])
                if key in seen:
                    continue
                seen.add(key)
                apps.append(entry)
        apps.sort(key=lambda item: (item["name"].casefold(), item["id"]))
        APP_CACHE["apps"] = apps
        APP_CACHE["time"] = now
        return [dict(item) for item in apps]


def search_installed_apps(query: str = "", limit: int = 60) -> list[dict]:
    needle = str(query or "").strip().casefold()
    apps = installed_apps()
    if needle:
        apps = [app for app in apps if needle in app["name"].casefold() or needle in app["id"].casefold()
                or needle in app["command"].casefold()]
    return apps[:max(1, min(120, int(limit or 60)))]


def find_installed_app(target: str) -> dict | None:
    target = str(target or "").strip()
    if not target:
        return None
    apps = installed_apps()
    for app in apps:
        if app["id"] == target:
            return app
    for app in apps:
        if app["name"] == target:
            return app
    matches = search_installed_apps(target, 1)
    return matches[0] if matches else None


def _audio_devices() -> dict:
    result = _run_command(["pactl", "-f", "json", "list", "sinks"], {})
    sinks = []
    if result.get("ok"):
        raw = result.get("output") or "[]"
        start = raw.find("[")
        end = raw.rfind("]")
        if start >= 0 and end > start:
            raw = raw[start:end + 1]
        try:
            for item in json.loads(raw):
                if not isinstance(item, dict):
                    continue
                volumes = item.get("volume") or {}
                first_volume = next(iter(volumes.values()), {}) if isinstance(volumes, dict) else {}
                sinks.append({
                    "id": item.get("index"),
                    "name": item.get("name", ""),
                    "description": item.get("description", ""),
                    "mute": bool(item.get("mute", False)),
                    "volume": first_volume.get("value_percent", ""),
                })
        except ValueError:
            pass
    default_result = _run_command(["pactl", "get-default-sink"], {})
    return {"sinks": sinks,
            "default": default_result.get("output", "").strip() if default_result.get("ok") else ""}


def _activity_media() -> dict:
    if shutil.which("playerctl"):
        result = _run_command(["playerctl", "metadata", "--format",
                               "{{title}}\t{{artist}}\t{{status}}"], load_config())
        if result.get("ok"):
            parts = str(result.get("output") or "").split("\t")
            if len(parts) >= 3 and parts[2].strip().lower() in ("playing", "paused"):
                return {"title": parts[0].strip(), "artist": parts[1].strip(),
                        "status": parts[2].strip().lower()}
    try:
        state = _android_media_state(load_config())
        if state.get("playing") and state.get("title"):
            description = str(state.get("description") or "")
            parts = [part.strip() for part in description.split(",") if part.strip()]
            return {"title": str(state.get("title") or ""),
                    "artist": parts[1] if len(parts) > 1 else "",
                    "status": "playing"}
    except Exception:
        pass
    return {}

def _activity_web() -> list[dict]:
    """Read recent browser history from local SQLite copies (metadata only)."""
    items: list[dict] = []
    chrome = Path.home() / ".config/google-chrome/Default/History"
    if chrome.is_file():
        try:
            import sqlite3
            temp = STATE_DIR / "chrome-history.tmp"
            shutil.copy2(chrome, temp)
            db = sqlite3.connect(str(temp))
            for url, title, ts in db.execute(
                    "SELECT url,title,last_visit_time FROM urls "
                    "ORDER BY last_visit_time DESC LIMIT 8"):
                items.append({"url": str(url or ""), "title": str(title or "")})
            db.close()
            temp.unlink(missing_ok=True)
        except Exception:
            pass
    firefox = Path.home() / ".mozilla/firefox"
    if firefox.is_dir():
        try:
            import sqlite3
            dbs = sorted(firefox.glob("*/places.sqlite"), key=lambda p: p.stat().st_mtime,
                         reverse=True)
            if dbs:
                temp = STATE_DIR / "firefox-history.tmp"
                shutil.copy2(dbs[0], temp)
                db = sqlite3.connect(str(temp))
                for url, title in db.execute(
                        "SELECT url,title FROM moz_places WHERE last_visit_date IS NOT NULL "
                        "ORDER BY last_visit_date DESC LIMIT 8"):
                    items.append({"url": str(url or ""), "title": str(title or "")})
                db.close()
                temp.unlink(missing_ok=True)
        except Exception:
            pass
    return items


def _activity_app_name(value: str) -> str:
    for app in android_apps():
        if value in (app.get("package"), app.get("name")):
            return str(app.get("name") or value)
    for app in installed_apps():
        if value in (app.get("id"), app.get("name")):
            return str(app.get("name") or value)
    return str(value or "")


def _build_activity_recorder() -> ActivityRecorder:
    cfg = load_config()
    act = cfg.get("activity") if isinstance(cfg.get("activity"), dict) else {}
    return ActivityRecorder(
        STATE_DIR / "activity.sqlite3",
        window_provider=lambda: _focused_window_info(load_config()),
        media_provider=_activity_media,
        web_provider=_activity_web,
        name_resolver=_activity_app_name,
        retention_days=int(act.get("retention_days") or 30),
        poll_seconds=float(act.get("poll_seconds") or 5),
    )


def _build_knowledge() -> UserKnowledgeBase:
    return UserKnowledgeBase(STATE_DIR / "aif.sqlite3")


_PERCEPTION_CACHE: dict = {}
_PERCEPTION_LOCK = threading.RLock()
_OCR_CACHE: dict = {}
_OCR_LOCK = threading.RLock()
_GROUNDING_CACHE: dict = {}
_GROUNDING_LOCK = threading.RLock()


def _screen_ocr_text() -> str:
    """Capture and OCR the focused window, cached for 20 seconds."""
    now = time.time()
    with _OCR_LOCK:
        cached = _OCR_CACHE.get("value") or {}
        if now - float(_OCR_CACHE.get("ts") or 0) < 20 and cached:
            return str(cached.get("text") or "")
    config = load_config()
    try:
        geom = _focused_window_geometry(config)
        geometry = ""
        if geom.get("width") and geom.get("height"):
            geometry = (f"{int(geom['width'])}x{int(geom['height'])}"
                        f"+{int(geom.get('x') or 0)}+{int(geom.get('y') or 0)}")
        capture = _screen_capture().capture(geometry, label="app-perception")
        if not capture.get("ok"):
            return ""
        raw, _ = _deepseek_ocr(config, Path(str(capture["path"])), "text_recognition")
        blocks = parse_blocks(raw)
        text = "\n".join(str(block.get("text") or "") for block in blocks)[:800] \
            or _clean_ocr_text(raw)[:800]
    except Exception:
        text = ""
    with _OCR_LOCK:
        _OCR_CACHE.update({"ts": now, "value": {"text": text}})
    return text


def _build_verified_ledger() -> VerifiedStateLedger:
    return VerifiedStateLedger(STATE_DIR / "verified_state.sqlite3")


_ANDROID_ACTIVITY_LOCK = threading.RLock()




_MPRIS_CACHE: dict = {}
_MPRIS_LOCK = threading.RLock()


def _mpris_identities() -> list[dict]:
    """Desktop media players (Spotify/QQ音乐/VLC/...) via MPRIS."""
    if not shutil.which("playerctl"):
        return []
    now = time.time()
    with _MPRIS_LOCK:
        cached = _MPRIS_CACHE.get("value") or []
        if now - float(_MPRIS_CACHE.get("ts") or 0) < 10 and cached:
            return cached
    result: list[dict] = []
    try:
        listed = _run_command(["playerctl", "-l"], load_config())
        for name in [line.strip() for line in (listed.get("output") or "").splitlines()][:4]:
            if not name:
                continue
            raw = _run_command(["playerctl", "-p", name, "metadata", "--format",
                                "{{playerName}}\t{{title}}"], load_config())
            parts = (raw.get("output") or "").split("\t")
            result.append({"identity": name, "playerName": parts[0].strip() if parts else name,
                           "title": parts[1].strip() if len(parts) > 1 else ""})
    except Exception:
        pass
    with _MPRIS_LOCK:
        _MPRIS_CACHE.update({"ts": now, "value": result})
    return result


class _TerminalConfig:
    """Platform adapter: configuration port."""

    def get(self) -> dict:
        return load_config()


class _TerminalModel:
    """Platform adapter: model port (DeepSeek provider)."""

    def available(self) -> bool:
        return _deepseek_ready(load_config())

    def complete(self, prompt: str, *, max_tokens: int, temperature: float,
                 surface: str) -> dict | None:
        provider = _deepseek_provider(load_config())
        if provider is None:
            return None
        try:
            reply = provider.complete(ModelRequest(
                messages=[{"role": "user", "content": prompt}],
                max_tokens=max_tokens, temperature=temperature,
                options={"surface": surface, "thinking": "disabled", "server_tools": []}))
            return {"text": str(getattr(reply, "text", "") or "")}
        except Exception:
            return None


class _TerminalTools:
    """Platform adapter: capability port (all side effects via registry)."""

    def execute(self, name: str, arguments: dict,
                operation_id: str = "", retry_uncertain: bool = False, authorize=None) -> dict:
        config = load_config()
        runtime = aif_runtime()
        registry = runtime.registry.scoped_tools(
            _tool_specs(config, ""),
            lambda tool, args, sid: _execute_tool(tool, args, config, sid))
        result = registry.execute(
            name, arguments, session_id="interaction",
            operation_id=operation_id, retry_uncertain=retry_uncertain, authorize=authorize)
        return result.to_dict()


class _TerminalPerception:
    """Platform adapter: perception / knowledge ports."""

    def focused_window(self) -> dict:
        return _focused_window_info(load_config())

    def windows(self) -> list[dict]:
        return _niri_windows(load_config())

    def primary_selection(self) -> str:
        # Do not alter the clipboard, synthesize keys, start OCR, or read files.
        from aif.proactive.commands import MAX_SELECTION
        deadline = time.monotonic() + 1.5
        try:
            with subprocess.Popen(["wl-paste", "--primary", "--no-newline", "--type", "text"],
                                  env=_graphical_env(), stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
                buffer = bytearray()
                try:
                    while len(buffer) <= MAX_SELECTION * 4:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not select.select([child.stdout], [], [], remaining)[0]:
                            return ""
                        block = os.read(child.stdout.fileno(), 4096)
                        if not block:
                            return (buffer.decode("utf-8") if child.wait(timeout=max(0.01, remaining)) == 0
                                    else "")
                        buffer.extend(block)
                finally:
                    if child.poll() is None:
                        child.kill()
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return ""
        return ""

    def a11y(self, *, limit: int = 2000) -> dict:
        if not a11y_available():
            return {"ok": False, "nodes": []}
        try:
            return a11y_observe(limit=limit)
        except Exception:
            return {"ok": False, "nodes": []}

    def ocr(self) -> str:
        return _screen_ocr_text()

    def android_foreground(self) -> dict:
        return _android_foreground()

    def android_nodes(self) -> list[dict]:
        try:
            nodes, _error = _android_ui_nodes(load_config())
            return [item for item in nodes or [] if isinstance(item, dict)]
        except Exception:
            return []

    def android_media(self) -> dict:
        try:
            value = _android_media_state(load_config())
            return value if isinstance(value, dict) else {}
        except Exception:
            return {}

    def mpris(self) -> list[dict]:
        return _mpris_identities()

    def installed_apps(self) -> list[dict]:
        return installed_apps()

    def recent_activity(self) -> list[dict]:
        return activity_recorder().rows(24 * 60)

    def knowledge_search(self, query: str, limit: int) -> list[dict]:
        return knowledge().search(query, limit)

    def knowledge_remember(self, value: str, *, domain: str, source: str,
                           confidence: float) -> None:
        knowledge().remember(value, domain=domain, source=source, confidence=confidence)


def _build_plugin_loader() -> AgentPluginLoader:
    """Explicit plugin discovery, owned by the composition root."""
    agent_cfg = load_config().get("agents") or {}
    if not isinstance(agent_cfg, dict):
        agent_cfg = {}
    dirs = [str(item) for item in (agent_cfg.get("extra_dirs") or [])]
    dirs.append(str(Path.home() / ".config/clavis/agents"))
    return AgentPluginLoader(dirs)


def _submit_proactive_approval(request) -> dict:
    """Create a bound one-step task for a proactive action awaiting approval."""
    return aif_runtime().submit_action(
        request.capability, dict(request.arguments),
        goal=f"主动建议：{request.capability}", prefix="proactive")


def _build_application() -> Application:
    """Build the application once; AgentRuntime owns the instance."""
    return Application(
        config=_TerminalConfig(), model=_TerminalModel(), tools=_TerminalTools(),
        perception=_TerminalPerception(), state_dir=STATE_DIR,
        memory=TieredMemory(Path(aif_runtime().store.path)),
        plugin_loader=_AGENT_RUNTIME.get("plugins"),
        approval_sink=_submit_proactive_approval)


def _build_interaction_runtime() -> InteractionRuntime:
    """Compatibility accessor; the runtime now belongs to the application."""
    return application().runtime






_SITUATION_CACHE: dict = {}


def environment_context(config: dict) -> str:
    apps = installed_apps()
    lines = ["当前桌面环境：" + (os.environ.get("XDG_CURRENT_DESKTOP") or "unknown")
             + "；会话：" + (os.environ.get("XDG_SESSION_TYPE") or "wayland")]
    if apps:
        app_list = ", ".join(f"{app['name']} [{app['id']}]" for app in apps[:80])
        lines.append("已安装应用（可通过 list_installed_apps 搜索，通过 app_task 操作）：" + app_list)
    focused = _focused_window_info(config)
    identity = resolve_app(focused, apps)
    if identity.app_id or identity.title:
        lines.append("当前应用识别：" + describe_app(identity)
                     + f"（识别来源：{identity.source}，置信度 {identity.confidence:.2f}）"
                     + "用户问“这个应用/当前应用是做什么的”时，必须回答这个应用的真实用途，"
                     + "并说明用户此刻在它里面做什么，不要泛泛地说“活动切换”。")
        if str(focused.get("title") or "").strip():
            lines.append("用户当前所在窗口标题：" + str(focused["title"]).strip()
                         + "；回答“你在干什么/当前在做什么”必须引用这个标题里的具体任务或内容。")
        # Building a chat prompt must stay bounded and side-effect free.  Deep
        # perception remains available through the explicit app endpoint.
        perception = application().perception_for_window(focused, fast=True)
        if perception.functions:
            lines.append("当前应用真实功能（来自界面观测）：" + "、".join(perception.functions)
                         + f"（来源：{perception.source}，置信度 {perception.confidence:.2f}）"
                         + "请只围绕这些真实功能给用户提示，不要套用“总结页面”等通用话术。")
    windows_result = _niri_json(["windows"], config)
    if windows_result.get("ok"):
        try:
            windows = json.loads(windows_result.get("output") or "[]")
            current = [f"{w.get('id')}:{w.get('title', '')} ({w.get('app_id', '')})"
                       for w in windows if isinstance(w, dict)]
            if current:
                lines.append("当前 Niri 窗口：" + " | ".join(current[:12]))
        except ValueError:
            pass
    audio = _audio_devices()
    if audio["sinks"]:
        lines.append("音频输出设备：" + "; ".join(
            f"{item['description'] or item['name']} [{item['name']}]" for item in audio["sinks"]))
    android = _android_environment(config)
    if android.get("connected"):
        app_text = ", ".join(f"{item['name']} [{item['package']}]" for item in android.get("apps", []))
        lines.append("Android/Droidloom 已连接：" + app_text)
        if android.get("activity"):
            lines.append(android["activity"])
        lines.append("任何“打开应用并继续做某事/搜索/播放/发送”的多步目标优先调用 app_task，"
                     "不要只启动应用就结束；必须调用 app_task 循环观察、规划和执行。"
                     "Android 单步控制可用 android_semantic / android_ui_dump / android_find_and_tap；"
                     "不要绕过支付、下单、转账、发送等确认。")
    try:
        act = activity_recorder().summary(24)
        if act.get("events"):
            cats = ", ".join(f"{key}:{value // 60}分钟" for key, value in
                             list((act.get("categories") or {}).items())[:4])
            apps = ", ".join(item["name"] for item in (act.get("apps") or [])[:5])
            lines.append("最近 24 小时用户活动：" + (cats or "无分类") + "；常用：" + apps)
    except Exception:
        pass
    try:
        profile = knowledge().profile(16)
        if profile.get("items"):
            facts = "; ".join(f"{item['domain']}:{item['value']}"
                              for item in profile["items"][:12])
            lines.append("用户本地知识库偏好：" + facts)
        else:
            lines.append("用户本地知识库尚未建立；不要凭空给生活建议，只在与当前应用/当前内容相关时提问。")
    except Exception:
        pass
    lines.append("需要启动已安装应用时，先调用 app_task；不要仅凭窗口列表判断应用是否安装。")
    lines.append(
        "对话规则：只围绕当前应用、当前窗口内容和用户刚提到的对象回答；"
        "介绍应用时结合上面列出的真实功能，不编造功能；"
        "结尾只提一个与当前操作/内容直接相关的后续问题或可执行的下一步，"
        "不要追加休息、健康、点餐、娱乐等无关建议，也不要重复用户已知的信息。"
    )
    return "\n".join(lines)


ANDROID_APP_RE = re.compile(r"droidloomctl\s+launch\s+(\S+)(?:\s+--component\s+(\S+))?")
ANDROID_KEYCODES = {
    "home": 3, "back": 4, "call": 5, "endcall": 6, "volumeup": 24, "volumedown": 25,
    "power": 26, "camera": 27, "menu": 82, "notification": 83, "search": 84,
    "enter": 66, "tab": 61, "escape": 111, "delete": 67, "forward_del": 112,
    "move_home": 122, "move_end": 123, "page_up": 92, "page_down": 93,
    "up": 19, "down": 20, "left": 21, "right": 22, "center": 23,
}


def android_apps() -> list[dict]:
    result = []
    for app in installed_apps():
        match = ANDROID_APP_RE.search(app.get("command", ""))
        if not match:
            continue
        package = match.group(1)
        component = match.group(2) or ""
        result.append({
            "name": app["name"],
            "desktop_id": app["id"],
            "package": package,
            "component": component,
            "command": app.get("command", ""),
        })
    return result


def android_serial(config: dict) -> str:
    cc = _computer_config(config)
    configured = str(cc.get("adb_serial") or "").strip()
    if configured:
        return configured
    result = _run_command(["adb", "devices"], config)
    if not result.get("ok"):
        return ""
    for line in (result.get("output") or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            return parts[0]
    return ""


def _adb(config: dict, args: list[str]) -> dict:
    serial = android_serial(config)
    if not serial:
        return _tool_error("没有可用的 ADB Android 设备")
    return _run_command(["adb", "-s", serial] + args, config)


















@lru_cache(maxsize=1)
def android_operator_services() -> AndroidOperatorServices:
    return AndroidOperatorServices(
        execute_tool=_execute_tool,
        load_config=load_config,
        adb=_adb,
        android_serial=android_serial,
        android_apps=android_apps,
        find_installed_app=find_installed_app,
        mcp_call_tool=_mcp_call_tool,
        mcp_refresh=_mcp_refresh,
        mcp_servers_config=_mcp_servers_config,
        mcp_full_name=lambda server, tool: mcp_runtime().full_name(server, tool),
        desktop_app_for=_desktop_app_for,
        desktop_click=_desktop_click,
        desktop_focus_is_app=_desktop_focus_is_app,
        desktop_goal_verified=_desktop_goal_verified,
        desktop_message_flow=_desktop_message_flow,
        desktop_observe=_desktop_observe,
        desktop_semantic_plan=_desktop_semantic_plan,
        desktop_type_text=_desktop_type_text,
        desktop_window_for=_desktop_window_for,
        niri_action=_niri_action,
        send_key=_send_key,
        clean_ocr_text=_clean_ocr_text,
        deepseek_ocr=_deepseek_ocr,
        deepseek_ready=_deepseek_ready,
        prepare_ocr_image=_prepare_ocr_image,
        vision_detect=_android_vision_detect,
        control_memory=ControlMemory(STATE_DIR / "aif.sqlite3"),
        control_planner=LlmControlPlanner(provider_getter=_deepseek_provider),
        control_sessions=ControlSessionStore(STATE_DIR / "aif.sqlite3"),
        calibrator=ConfidenceCalibrator(path=STATE_DIR / "aif.sqlite3"),
        preferences=PreferenceStore(STATE_DIR / "aif.sqlite3"),
        icon_templates=IconTemplateStore(STATE_DIR / "icon-templates"),
        ui_tracker=UiStateTracker(store=UiStateStore(STATE_DIR / "aif.sqlite3")),
        skills=SkillStore(STATE_DIR / "aif.sqlite3"),
        user_model=UserModel(STATE_DIR / "aif.sqlite3"),
        screen_capture=_screen_capture,
        vision_provider=_vision_provider,
        surface_provider=_surface_provider,
        state_dir=STATE_DIR,
        app_risk_words=_APP_RISK_WORDS,
    )


def _android_foreground(*args, **kwargs):
    return _android_ops._android_foreground(android_operator_services(), *args, **kwargs)


def _android_ui_nodes(*args, **kwargs):
    return _android_ops._android_ui_nodes(android_operator_services(), *args, **kwargs)


def _android_tap_node(*args, **kwargs):
    return _android_ops._android_tap_node(android_operator_services(), *args, **kwargs)


def _android_find_node(*args, **kwargs):
    return _android_ops._android_find_node(android_operator_services(), *args, **kwargs)


def _android_environment(*args, **kwargs):
    return _android_ops._android_environment(android_operator_services(), *args, **kwargs)


def _mobile_mcp_tool(*args, **kwargs):
    return _android_ops._mobile_mcp_tool(android_operator_services(), *args, **kwargs)


def _mobile_mcp_call(*args, **kwargs):
    return _android_ops._mobile_mcp_call(android_operator_services(), *args, **kwargs)


def _android_ocr_nodes(*args, **kwargs):
    return _android_ops._android_ocr_nodes(android_operator_services(), *args, **kwargs)


def _android_locate_label(*args, **kwargs):
    return _android_ops._android_locate_label(android_operator_services(), *args, **kwargs)


def _android_semantic(*args, **kwargs):
    return _android_ops._android_semantic(android_operator_services(), *args, **kwargs)


def _android_package_for(*args, **kwargs):
    return _android_ops._android_package_for(android_operator_services(), *args, **kwargs)


def _android_search_entry(*args, **kwargs):
    return _android_ops._android_search_entry(android_operator_services(), *args, **kwargs)


def _android_find_play_control(*args, **kwargs):
    return _android_ops._android_find_play_control(android_operator_services(), *args, **kwargs)


def _android_search_flow(*args, **kwargs):
    return _android_ops._android_search_flow(android_operator_services(), *args, **kwargs)


def _android_pick_result(*args, **kwargs):
    return _android_ops._android_pick_result(android_operator_services(), *args, **kwargs)


def _android_foreground_has(*args, **kwargs):
    return _android_ops._android_foreground_has(android_operator_services(), *args, **kwargs)


def _android_media_state(*args, **kwargs):
    return _android_ops._android_media_state(android_operator_services(), *args, **kwargs)


def _android_tap_at(*args, **kwargs):
    return _android_ops._android_tap_at(android_operator_services(), *args, **kwargs)


def _android_dismiss_overlay(*args, **kwargs):
    return _android_ops._android_dismiss_overlay(android_operator_services(), *args, **kwargs)


def _android_direct_target(*args, **kwargs):
    return _android_ops._android_direct_target(android_operator_services(), *args, **kwargs)


def _android_actionable(*args, **kwargs):
    return _android_ops._android_actionable(android_operator_services(), *args, **kwargs)


def _android_goal_verified(*args, **kwargs):
    return _android_ops._android_goal_verified(android_operator_services(), *args, **kwargs)


def _android_install_succeeded(*args, **kwargs):
    return _android_ops._android_install_succeeded(android_operator_services(), *args, **kwargs)


def _android_app_task(*args, **kwargs):
    return _android_ops._android_app_task(android_operator_services(), *args, **kwargs)


def _desktop_app_task(*args, **kwargs):
    return _android_ops._desktop_app_task(android_operator_services(), *args, **kwargs)


def _app_task(*args, **kwargs):
    return _android_ops._app_task(android_operator_services(), *args, **kwargs)


def _android_screenshot(*args, **kwargs):
    return _android_ops._android_screenshot(android_operator_services(), *args, **kwargs)


























def _mobile_device(*args, **kwargs):
    return _android_ops._mobile_device(android_operator_services(), *args, **kwargs)


def _node_label(*args, **kwargs):
    return _android_ops._node_label(android_operator_services(), *args, **kwargs)


def _mobile_screen_size(*args, **kwargs):
    return _android_ops._mobile_screen_size(android_operator_services(), *args, **kwargs)


def _mobile_observe(*args, **kwargs):
    return _android_ops._mobile_observe(android_operator_services(), *args, **kwargs)


def _vision_plan(*args, **kwargs):
    return _android_ops._vision_plan(android_operator_services(), *args, **kwargs)


def _mobile_semantic_plan(*args, **kwargs):
    return _android_ops._mobile_semantic_plan(android_operator_services(), *args, **kwargs)


def _mobile_find_node(*args, **kwargs):
    return _android_ops._mobile_find_node(android_operator_services(), *args, **kwargs)


def _mobile_execute_step(*args, **kwargs):
    return _android_ops._mobile_execute_step(android_operator_services(), *args, **kwargs)


def _goal_query(*args, **kwargs):
    return _android_ops._goal_query(android_operator_services(), *args, **kwargs)


def _goal_target(*args, **kwargs):
    return _android_ops._goal_target(android_operator_services(), *args, **kwargs)


def _observation_contains(*args, **kwargs):
    return _android_ops._observation_contains(android_operator_services(), *args, **kwargs)


def _goal_wants_result(*args, **kwargs):
    return _android_ops._goal_wants_result(android_operator_services(), *args, **kwargs)


def _media_matches_goal(*args, **kwargs):
    return _android_ops._media_matches_goal(android_operator_services(), *args, **kwargs)


def _vision_reachable(*args, **kwargs):
    return _android_ops._vision_reachable(android_operator_services(), *args, **kwargs)


def _simple_open_goal(*args, **kwargs):
    return _android_ops._simple_open_goal(android_operator_services(), *args, **kwargs)


def _node_click_point(*args, **kwargs):
    return _android_ops._node_click_point(android_operator_services(), *args, **kwargs)


def _desktop_app_for(goal: str) -> dict | None:
    """Find the longest installed desktop app name mentioned in a goal."""
    text = str(goal or "").casefold()
    best = None
    best_score = 0
    for app in installed_apps():
        name = str(app.get("name") or "")
        app_id = str(app.get("id") or "")
        for token in (name.casefold(), app_id.casefold()):
            if token and token in text and len(token) > best_score:
                best, best_score = app, len(token)
    return best
















































def _desktop_window_for(config: dict, app: dict) -> dict | None:
    result = _niri_json(["windows"], config)
    if not result.get("ok"):
        return None
    try:
        windows = json.loads(result.get("output") or "[]")
    except ValueError:
        return None
    app_id = str(app.get("id") or "")
    name = str(app.get("name") or "")
    for window in windows:
        if not isinstance(window, dict):
            continue
        wid = str(window.get("app_id") or "")
        title = str(window.get("title") or "")
        if (app_id and app_id in wid) or (name and (name in title or name in wid)):
            return window
    return None


def _desktop_focus_is_app(config: dict, app: dict | None) -> bool:
    if not app:
        return True
    info = _focused_window_info(config)
    app_id = str(app.get("id") or "")
    name = str(app.get("name") or "")
    focused_id = str(info.get("app_id") or "")
    title = str(info.get("title") or "")
    return bool((app_id and app_id in focused_id)
                or (name and (name in title or name in focused_id)))


def _desktop_goal_verified(config: dict, app: dict | None, goal: str,
                           observation: dict) -> bool:
    query = _goal_query(goal)
    window = observation.get("window") if isinstance(observation, dict) else {}
    title = str((window or {}).get("title") or "")
    if query and query.casefold() in title.casefold():
        return True
    # Browsers expose the current URL through the address bar. This is a
    # universal browser affordance, not a per-site rule.
    app_id = str((app or {}).get("id") or "").lower()
    app_title = str((window or {}).get("app_id") or "").lower()
    is_browser = any(token in app_id + " " + app_title
                     for token in ("chrome", "chromium", "firefox", "browser"))
    if query and is_browser:
        _send_key(config, "l", ("ctrl",))
        time.sleep(0.15)
        _send_key(config, "c", ("ctrl",))
        time.sleep(0.25)
        current = _clipboard_text(config)
        if query.casefold() in urllib.parse.unquote(current).casefold():
            return True
    return False


def _desktop_observe(config: dict) -> dict:
    info = _focused_window_info(config)
    geometry = _focused_window_geometry(config)
    capture_geometry = ""
    if geometry.get("width") and geometry.get("height"):
        capture_geometry = (f"{int(geometry['width'])}x{int(geometry['height'])}"
                            f"+{int(geometry.get('x') or 0)}+{int(geometry.get('y') or 0)}")
    capture = _screen_capture().capture(capture_geometry, label="app-operator")
    text = ""
    path = ""
    blocks: list[dict] = []
    prepared_size = [0, 0]
    capture_size = [0, 0]
    if capture.get("ok"):
        path = str(capture.get("path") or "")
        if _deepseek_ready(config):
            try:
                from PIL import Image
                prepared, _, _ = _prepare_ocr_image(path)
                with Image.open(path) as image:
                    capture_size = list(image.size)
                with Image.open(prepared) as image:
                    prepared_size = list(image.size)
                raw, pages = _deepseek_ocr(config, Path(prepared), "rich_layout_recognition")
                blocks = parse_blocks(raw)
                text = "\n".join(str(block.get("text") or "") for block in blocks).strip()
                if not text:
                    text = _clean_ocr_text(raw)
            except Exception:
                text = ""
    a11y = {}
    try:
        if a11y_available():
            a11y = a11y_observe(limit=6000)
    except Exception:
        a11y = {}
    return {"ok": bool(path or info), "window": info, "screenshot": path,
            "geometry": geometry, "ocr_text": text[:12000],
            "blocks": blocks[:120], "prepared_size": prepared_size,
            "capture_size": capture_size,
            "a11y": a11y, "a11y_nodes": a11y.get("nodes") or []}


def _desktop_semantic_plan(config: dict, goal: str, observation: dict,
                           history: list[dict] | None = None) -> dict:
    provider = _surface_provider()
    if provider is None:
        return {"ok": False, "error": "没有可用的模型供应商"}
    history_lines = []
    for item in (history or [])[-8:]:
        if isinstance(item, dict):
            history_lines.append(
                f"- {item.get('action')} {item.get('text') or item.get('key') or item.get('target') or ''} "
                f"({item.get('result') or ''})")
    prompt = (
        "You are a general-purpose desktop GUI operator. Return JSON only, one next action.\n"
        "Use the visible text and window title; do not assume an app-specific layout. "
        "The available actions are generic keyboard and pointer primitives.\n"
        "Schema: {\"action\":\"key|type|click|wait|observe|done\","
        "\"key\":\"a|Return|Escape|Tab|Up|Down\","
        "\"modifiers\":[\"ctrl\",\"shift\",\"alt\"],"
        "\"text\":\"\",\"x\":0,\"y\":0,\"seconds\":1,"
        "\"done\":false,\"reason\":\"\"}\n"
        "Rules: use key for shortcuts (e.g. ctrl+f to find, ctrl+l for a browser address bar), "
        "type for text, click only when a visible control is at x/y, and done only when the "
        "goal is visibly satisfied. If the screen is still loading, use observe/wait. "
        "Do not perform payments, orders, sends, deletes or destructive actions without "
        "explicit user confirmation.\n\n"
        "Goal: " + str(goal) + "\n"
        "Window: " + str((observation.get("window") or {}).get("title") or "") + "\n"
        "Visible text:\n" + str(observation.get("ocr_text") or "")[:6000] +
        ("\nRecent actions:\n" + "\n".join(history_lines) if history_lines else ""))
    try:
        reply = provider.complete(ModelRequest(
            messages=[{"role": "user", "content": prompt}],
            system="General desktop UI operator. Answer with one JSON object only.",
            max_tokens=600, temperature=0.1,
            options={"surface": "app-operator", "thinking": "disabled"}))
    except Exception as error:
        return {"ok": False, "error": str(error)}
    raw = str(getattr(reply, "text", "") or "")
    match = re.search(r"\{[\s\S]*\}", raw)
    try:
        return json.loads(match.group(0) if match else raw)
    except (ValueError, TypeError):
        return {"ok": False, "error": "无法解析桌面操作计划"}


def _clipboard_prepare(text: str) -> bool:
    """Put text on the Wayland clipboard without blocking on the owner process."""
    try:
        process = subprocess.Popen(
            ["wl-copy", "--paste-once"], stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=_graphical_env())
        process.stdin.write(str(text).encode("utf-8"))
        process.stdin.close()
        return True
    except Exception:
        return False


def _desktop_type_text(config: dict, text: str) -> dict:
    info = _focused_window_info(config)
    app_id = str(info.get("app_id") or "").lower()
    # wtype handles Unicode directly in WeChat/Electron editors. Terminal
    # emulators use clipboard paste because their shell may interpret keys.
    is_terminal = any(token in app_id for token in ("alacritty", "kitty", "terminal", "luma"))
    if is_terminal and _clipboard_prepare(text):
        time.sleep(0.25)
        pasted = _send_key(config, "v", ("ctrl", "shift"))
        if pasted.get("ok"):
            return pasted
    result = _run_command(["wtype", "--", text], config)
    if result.get("ok"):
        return result
    if not is_terminal and _clipboard_prepare(text):
        time.sleep(0.25)
        pasted = _send_key(config, "v", ("ctrl",))
        if pasted.get("ok"):
            return pasted
    if "wps" in app_id or "wpsoffice" in app_id:
        return _run_command(["xdotool", "type", "--clearmodifiers", "--delay", "1", text], config)
    # Xwayland apps may not accept wtype; try the X11 fallback.
    return _run_command(["xdotool", "type", "--clearmodifiers", "--delay", "1", text], config)


def _desktop_click(config: dict, x: int, y: int) -> dict:
    result = _run_command(["ydotool", "mousemove", "--absolute", str(x), str(y)], config)
    if result.get("ok"):
        clicked = _run_command(["ydotool", "click", "0xC0"], config)
        if clicked.get("ok"):
            return clicked
    return _run_command(["xdotool", "mousemove", "--sync", str(x), str(y),
                         "click", "1"], config)






_MESSAGE_GOAL = re.compile(
    r"(?:给|向)\s*(?P<contact>[^\s，,。；;]{1,40}?)\s*"
    r"(?:发(?:送|一句|消息)?|说|输入|写)\s*(?:一句|消息|：|:)?\s*"
    r"(?P<text>[^\n]{1,200})$", re.I)


def _parse_message_goal(goal: str) -> dict:
    match = _MESSAGE_GOAL.search(str(goal or ""))
    if not match:
        return {}
    return {"contact": match.group("contact").strip(),
            "text": match.group("text").strip()}


_APP_RISK_WORDS = re.compile(
    r"发送|发消息|发一句|发条|发个|告诉|发给|转账|支付|付款|下单|购买|删除|"
    r"确认订单|清空|卸载|拉黑|举报|语音通话|视频通话|"
    r"\b(?:send|message|pay|buy|delete|transfer|call)\b", re.I)


def _desktop_clear_field(config: dict) -> None:
    _send_key(config, "a", ("ctrl",))
    time.sleep(0.1)
    _run_command(["wtype", "-k", "BackSpace"], config)
    time.sleep(0.1)


def _desktop_message_flow(config: dict, app: dict, goal: str,
                          confirm: bool = False) -> dict | None:
    """Generic IM compose flow: search contact, open chat, type text.

    The final Enter (send) is only issued when the caller explicitly passes a
    send-confirmed goal; the default path leaves the message as a draft.
    """
    message = _parse_message_goal(goal)
    if not message:
        return None
    window = _desktop_window_for(config, app)
    if not window:
        return None
    _niri_action(["focus-window", "--id", str(window.get("id"))], config)
    time.sleep(0.3)
    # Search shortcut is a conventional affordance in desktop IM clients.
    search = _send_key(config, "f", ("ctrl",))
    time.sleep(0.3)
    _desktop_clear_field(config)
    typed_contact = _desktop_type_text(config, message["contact"])
    time.sleep(0.4)
    _send_key(config, "Return")
    time.sleep(1.2)
    _desktop_clear_field(config)
    typed_message = _desktop_type_text(config, message["text"])
    wants_send = bool(re.search(r"发送|发一句|发消息|send|message", goal, re.I))
    if wants_send and confirm:
        time.sleep(0.2)
        _send_key(config, "Return")
        sent = True
    else:
        sent = False
    return {"ok": bool(typed_contact.get("ok") and typed_message.get("ok")),
            "backend": "desktop", "app": app.get("name") or "",
            "contact": message["contact"], "text": message["text"],
            "sent": sent, "draft": not sent,
            "steps": [{"action": "search_contact", "contact": message["contact"]},
                      {"action": "type_message", "text": message["text"]},
                      {"action": "send" if sent else "draft"}]}








# ---------------------------------------------------------------------------
# DeepSeek application APIs: ASR, TTS, OCR and the Files API.
#
# These endpoints are not OpenAI-compatible chat resources.  They are reached
# through the AIF DeepSeek provider, so the daemon and the cognitive engine
# share one implementation of the DeepSeek contract.
# ---------------------------------------------------------------------------


_PROVIDER_LOCK = threading.RLock()
_PROVIDER_CACHE: dict[tuple, object] = {}


def _deepseek_ready(config: dict) -> bool:
    """True when the DeepSeek application APIs can be reached with this config."""
    if provider_kind(config) != "deepseek":
        return False
    return bool(str(config.get("api_key") or "").strip())


def _deepseek_provider(config: dict):
    """Return a cached DeepSeek provider, or None when it cannot be used."""
    if not _deepseek_ready(config):
        return None
    signature = (str(config.get("base_url") or ""),
                 hashlib.sha256(str(config.get("api_key") or "").encode()).hexdigest()[:16],
                 str(config.get("model") or ""),
                 int(config.get("timeout") or 120))
    with _PROVIDER_LOCK:
        provider = _PROVIDER_CACHE.get(signature)
        if provider is None:
            provider = build_provider(config)
            _PROVIDER_CACHE.clear()
            _PROVIDER_CACHE[signature] = provider
        return provider








def _prepare_ocr_image(path: str, max_dim: int = 1280) -> tuple[str, int, int]:
    """Resize a screenshot before OCR.

    Large 3048px Android/desktop captures often make the OCR service return an
    empty result or a raw image tag.  A normal-sized JPEG is both faster and
    more reliable; callers can scale returned boxes back to the original.
    """
    try:
        from PIL import Image
        image = Image.open(path).convert("RGB")
        original = image.size
        image.thumbnail((max_dim, max_dim))
        output = STATE_DIR / f"ocr-{uuid.uuid4().hex[:12]}.jpg"
        image.save(output, "JPEG", quality=82, optimize=True)
        os.chmod(output, 0o600)
        return str(output), original[0], original[1]
    except Exception:
        return str(path), 0, 0


def _deepseek_ocr(config: dict, path: Path, purpose: str,
                  timeout: int | None = None) -> tuple[str, int]:
    """OCR through the DeepSeek OCR API; returns (text, page_count)."""
    provider = _deepseek_provider(config)
    if provider is None:
        raise RuntimeError("DeepSeek OCR 不可用")
    try:
        result = provider.ocr(str(path), purpose=purpose, timeout=timeout)
    except TypeError:
        result = provider.ocr(str(path), purpose=purpose)
    pages = [page for page in (result.get("pages") or []) if isinstance(page, dict)]
    texts = [str(page.get("text") or "") for page in pages]
    return "\n\n".join(item for item in texts if item.strip()), \
        int(result.get("page_count") or len(pages))


def _deepseek_upload_file(config: dict, path: Path, purpose: str) -> str:
    """Upload a document to the DeepSeek Files API and return its file id."""
    provider = _deepseek_provider(config)
    if provider is None:
        raise RuntimeError("DeepSeek 文件上传不可用")
    result = provider.upload_file(str(path), purpose=purpose)
    payload = result.get("file") if isinstance(result.get("file"), dict) else {}
    file_id = str(payload.get("id") or "")
    if not file_id:
        raise RuntimeError("文件上传没有返回 file id")
    return file_id





















_VOICE_RUNTIME: VoiceRuntime | None = None
_VOICE_RUNTIME_LOCK = threading.Lock()


def voice_runtime() -> VoiceRuntime:
    global _VOICE_RUNTIME
    with _VOICE_RUNTIME_LOCK:
        if _VOICE_RUNTIME is None:
            _VOICE_RUNTIME = VoiceRuntime(
                state_dir=STATE_DIR,
                load_config=load_config,
                deepseek_ready=_deepseek_ready,
                deepseek_provider=_deepseek_provider,
                graphical_env=_graphical_env,
                wake_event=lambda text: execution_core().run(
                    "event", "interaction", {"kind": "wake", "text": text}),
                feedback=VoiceFeedbackStore(STATE_DIR / "aif.sqlite3"),
            )
        return _VOICE_RUNTIME


def _voice_config(config: dict) -> dict:
    return voice_runtime().voice_config(config)


def _voice_capabilities() -> dict:
    return voice_runtime().voice_capabilities()


def _voice_listen(config: dict) -> dict:
    return voice_runtime().listen(config)


def _tts_speak(config: dict, text: str) -> dict:
    return voice_runtime().tts_speak(config, text)


def _wake_start(config: dict) -> dict:
    return voice_runtime().wake_start(config)


def _wake_stop() -> dict:
    return voice_runtime().wake_stop()


def _wake_ack() -> dict:
    return voice_runtime().wake_ack()


def _voice_stop() -> dict:
    return voice_runtime().stop_voice()




























def session_path(session_id: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9_.-]", "_", session_id or "")
    return SESSIONS_DIR / (safe + ".json")


def load_history(session_id: str) -> list[dict]:
    """Load session history from the shared SQLite store.

    Older daemons wrote ``sessions/<id>.json``. On first access the legacy file
    is imported once; afterwards SQLite is the only durable copy.
    """
    try:
        messages = aif_runtime().store.load_messages(session_id, limit=MAX_HISTORY)
    except Exception:
        messages = []
    if messages:
        return messages
    try:
        data = json.loads(session_path(session_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    legacy = [m for m in data
              if isinstance(m, dict) and m.get("role") in ("user", "assistant")][-MAX_HISTORY:]
    if legacy:
        try:
            aif_runtime().store.replace_messages(session_id, legacy)
        except Exception:
            pass
    return legacy


def save_history(session_id: str, messages: list[dict]) -> None:
    """Persist session history in the shared SQLite store."""
    try:
        aif_runtime().store.replace_messages(session_id, messages[-MAX_HISTORY:])
        return
    except Exception:
        pass
    # Keep the daemon usable if SQLite is temporarily unavailable.
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    path = session_path(session_id)
    path.write_text(json.dumps(messages[-MAX_HISTORY:], ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    os.chmod(path, 0o600)


def endpoint(base_url: str, style: str) -> str:
    base = (base_url or "").rstrip("/")
    if not base:
        raise ValueError("请先在设置中填写 Base URL")
    if style == "responses":
        return base if base.endswith("/responses") else base + "/responses"
    return base if base.endswith("/chat/completions") else base + "/chat/completions"




def _computer_config(config: dict) -> dict:
    value = config.get("computer_control")
    return value if isinstance(value, dict) else {}


def _section_enabled(config: dict, name: str) -> bool:
    value = config.get(name)
    return not (isinstance(value, dict) and value.get("enabled") is False)


def _graphical_env() -> dict:
    """Recover the Wayland/Niri session environment for systemd user services."""
    env = os.environ.copy()
    runtime = Path(env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    if runtime.is_dir():
        env["XDG_RUNTIME_DIR"] = str(runtime)
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime}/bus")
    if not env.get("WAYLAND_DISPLAY"):
        try:
            sockets = sorted(item.name for item in runtime.glob("wayland-*")
                             if not item.name.endswith(".lock"))
        except OSError:
            sockets = []
        if sockets:
            env["WAYLAND_DISPLAY"] = sockets[0]
    if not env.get("NIRI_SOCKET"):
        try:
            sockets = sorted(runtime.glob("niri.*.sock"),
                             key=lambda item: item.stat().st_mtime, reverse=True)
        except OSError:
            sockets = []
        if sockets:
            env["NIRI_SOCKET"] = str(sockets[0])
    if not env.get("AT_SPI_BUS"):
        bus = runtime / "at-spi" / "bus_0"
        if bus.exists():
            env["AT_SPI_BUS"] = f"unix:path={bus}"
    return env


def _run_shell_sandboxed(command: str, config: dict,
                        input_text: str | None = None) -> dict:
    """Run a model/user shell command without exposing the host by default."""
    cc = _computer_config(config)
    timeout = max(3, min(120, int(cc.get("timeout") or 20)))
    sandbox_cfg = config.get("sandbox") if isinstance(config.get("sandbox"), dict) else {}
    try:
        timeout = max(3, min(timeout, int(sandbox_cfg.get("timeout") or timeout)))
    except (TypeError, ValueError):
        pass
    cwd = str(cc.get("working_dir") or "").strip() or str(Path.home())
    cwd = os.path.expanduser(cwd)
    try:
        result = SandboxManager(config_provider=lambda: config).run_shell(
            command, config, cwd=cwd, timeout=timeout, input_text=input_text)
    except SandboxUnavailable as error:
        return {"ok": False, "error": f"Shell 沙箱不可用：{error}"}
    except SandboxError as error:
        return {"ok": False, "error": f"Shell 沙箱启动失败：{error}"}
    if not result.ok:
        return {"ok": False, "error": result.error or result.output or "命令失败"}
    return {"ok": True, "output": result.output[:12000]}


def _run_streaming_command(command: str, config: dict, *,
                           on_output: Any = None,
                           timeout: float | None = None) -> dict:
    cc = _computer_config(config)
    limit = max(3, min(120, int(timeout or cc.get("timeout") or 20)))
    cwd = str(cc.get("working_dir") or "").strip() or str(Path.home())
    cwd = os.path.expanduser(cwd)
    try:
        result = SandboxManager(config_provider=lambda: config).stream_shell(
            command, config, cwd=cwd, timeout=limit,
            on_output=on_output or (lambda _text: None))
    except SandboxUnavailable as error:
        return {"ok": False, "error": f"Shell 沙箱不可用：{error}"}
    except SandboxError as error:
        return {"ok": False, "error": f"Shell 沙箱启动失败：{error}"}
    if not result.ok:
        return {"ok": False, "error": result.error or result.output or "命令失败"}
    return {"ok": True, "output": result.output[:12000]}


def _run_command(command, config: dict, input_text: str | None = None, shell: bool = False) -> dict:
    if shell:
        return _run_shell_sandboxed(str(command), config, input_text)
    cc = _computer_config(config)
    timeout = max(3, min(120, int(cc.get("timeout") or 20)))
    cwd = str(cc.get("working_dir") or "").strip() or None
    if cwd:
        cwd = os.path.expanduser(cwd)
    if (command and str(command[0]) != "wl-copy" and stream_sink_active()):
        result = SandboxManager._stream_process(
            [str(item) for item in command], cwd=cwd or str(Path.home()),
            timeout=timeout, on_output=emit_tool_output, sandbox="host",
            env=_graphical_env())
        if not result.ok:
            return {"ok": False, "error": result.error or result.output or "命令失败"}
        return {"ok": True, "output": result.output[:12000]}
    try:
        # wl-copy forks a long-lived selection owner.  Capturing its pipes makes
        # subprocess.run wait for that child forever, so do not capture them.
        capture = not command or command[0] != "wl-copy"
        completed = subprocess.run(
            command, shell=shell, cwd=cwd, input=input_text, text=True, timeout=timeout,
            capture_output=capture, stdout=None if capture else subprocess.DEVNULL,
            stderr=None if capture else subprocess.DEVNULL, env=_graphical_env())
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"命令超时（{timeout} 秒）"}
    except FileNotFoundError as error:
        return {"ok": False, "error": f"找不到命令：{error.filename or command}"}
    except Exception as error:
        return {"ok": False, "error": str(error)}
    stdout = (completed.stdout or "").strip()
    stderr = (completed.stderr or "").strip()
    if completed.returncode != 0:
        detail = (stderr or stdout or f"退出码 {completed.returncode}")[:8000]
        return {"ok": False, "error": detail}
    output = stdout
    if stderr:
        output = (output + "\n" + stderr).strip()
    return {"ok": True, "output": output[:12000]}


def _niri_json(command: list[str], config: dict) -> dict:
    return _run_command(["niri", "msg", "-j"] + command, config)


def _niri_action(command: list[str], config: dict) -> dict:
    return _run_command(["niri", "msg", "action"] + command, config)


def _clipboard_text(config: dict) -> str:
    result = _run_command(["wl-paste", "--no-newline"], config)
    return str(result.get("output") or "") if result.get("ok") else ""


def _clipboard_set(text: str, config: dict) -> bool:
    result = _run_command(["wl-copy"], config, input_text=str(text))
    return bool(result.get("ok"))


def _clean_ocr_text(text: str) -> str:
    value = str(text or "")
    value = re.sub(r"<[｜|]ref[｜|]>.*?<[｜|]/ref[｜|]>", " ", value, flags=re.S)
    value = re.sub(r"<[｜|]box[｜|]>.*?<[｜|]/box[｜|]>", " ", value, flags=re.S)
    value = re.sub(r"<[｜|][^｜|]*[｜|]>|\[\[[^\]]*\]\]", " ", value)
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r"\n\s*\n+", "\n\n", value)
    return value.strip()


def _send_key(config: dict, key: str, modifiers: tuple[str, ...] = ()) -> dict:
    """Send a shortcut to the focused app, using xdotool for Xwayland WPS."""
    info = _focused_window_info(config)
    app_id = str(info.get("app_id") or "").lower()
    if "wps" in app_id or "wpsoffice" in app_id:
        combo = "+".join(list(modifiers) + [key])
        return _run_command(["xdotool", "key", "--clearmodifiers", combo], config)
    command = ["wtype"]
    for modifier in modifiers:
        command += ["-M", modifier]
    command += ["-k", key]
    for modifier in reversed(modifiers):
        command += ["-m", modifier]
    return _run_command(command, config)


def _read_focused_app_text(config: dict, window_id: int | None = None,
                           max_chars: int = 24000) -> dict:
    """Select-all/copy in the focused app, then restore the clipboard."""
    if window_id is not None:
        focused = _niri_action(["focus-window", "--id", str(window_id)], config)
        if not focused.get("ok"):
            return _tool_error(str(focused.get("error") or "无法聚焦窗口"))
        time.sleep(0.2)
    previous = _clipboard_text(config)
    select_all = _send_key(config, "a", ("ctrl",))
    if not select_all.get("ok"):
        return _tool_error("无法发送 Ctrl+A：" + str(select_all.get("error") or ""))
    time.sleep(0.08)
    copy = _send_key(config, "c", ("ctrl",))
    if not copy.get("ok"):
        return _tool_error("无法发送 Ctrl+C：" + str(copy.get("error") or ""))
    time.sleep(0.35)
    text = _clipboard_text(config)
    # If the browser address bar had focus, Ctrl+A/C copied only the URL.
    # Escape returns focus to page content; retry once.
    if len(text.strip()) < 300 and re.match(r"^https?://\S+$", text.strip()):
        _send_key(config, "Escape")
        time.sleep(0.15)
        _send_key(config, "a", ("ctrl",))
        time.sleep(0.08)
        _send_key(config, "c", ("ctrl",))
        time.sleep(0.35)
        text = _clipboard_text(config)
    # Collapse the select-all selection so the app doesn't stay fully selected.
    _send_key(config, "Left")
    if previous:
        _clipboard_set(previous, config)
    else:
        _run_command(["wl-copy", "--clear"], config)
    source = "clipboard"
    if len(text.strip()) < 8:
        # Many Electron/Web apps do not expose select-all through synthetic
        # keys. Fall back to screen OCR of the focused window.
        capture = _screen_capture().capture("", label="app-read")
        if capture.get("ok"):
            try:
                ocr_text, _pages = _deepseek_ocr(load_config(), Path(capture["path"]),
                                                 "rich_layout_recognition")
                text = _clean_ocr_text(ocr_text)
                source = "ocr"
            except Exception:
                pass
    if not text.strip():
        return _tool_error("没有读取到文字；该应用既不响应 Ctrl+A/Ctrl+C，也无法 OCR")
    return {"ok": True, "output": {
        "text": text[:max_chars],
        "chars": len(text),
        "truncated": len(text) > max_chars,
        "clipboard_restored": bool(previous),
        "source": source,
    }}




def _tool_catalog_services() -> ToolCatalogServices:
    """Explicit dependencies for the model-facing tool catalog."""
    return ToolCatalogServices(
        computer_config=_computer_config,
        section_enabled=_section_enabled,
        deepseek_ready=_deepseek_ready,
        discover_skills=_discover_skills,
        mcp_all_tools=_mcp_all_tools,
        mcp_config=_mcp_config,
        mcp_summary=_mcp_summary,
        mcp_allowed=lambda name, cfg: ExtensionPolicy(lambda: cfg).allows(name),
        session_attachments=lambda sid: _SESSION_ATTACHMENTS.get(str(sid or ""), set()),
    )


def _tool_specs(config: dict, session_id: str = "") -> list[dict]:
    return _tool_port_specs(_TOOL_PORT, config, session_id)


def _document_output_path(raw: str, fmt: str) -> Path:
    name = str(raw or "").strip()
    if not name:
        name = "clavis-" + time.strftime("%Y%m%d-%H%M%S") + "." + fmt
    path = Path(name).expanduser()
    if not path.is_absolute():
        path = Path.home() / "Documents" / path
    if path.suffix.lower() != "." + fmt:
        path = path.with_suffix("." + fmt)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path.resolve()


def _pandoc_document(fmt: str, out_path: Path, title: str, content: str, timeout: int) -> str | None:
    pandoc = PANDOC_BIN if PANDOC_BIN.exists() else Path(shutil.which("pandoc") or "")
    if not str(pandoc) or not pandoc.is_file():
        return "pandoc 未安装，无法生成 Word/PPT 文档"
    text = content
    if title and not re.match(r"^#\s", text.lstrip()):
        text = f"# {title}\n\n{text}"
    if fmt == "pptx" and not re.search(r"^#\s", text, re.M):
        text = "# 演示文稿\n\n" + text
    handle_fd, md_path = tempfile.mkstemp(suffix=".md", prefix="clavis-doc-")
    try:
        with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        env = os.environ.copy()
        extra = os.pathsep.join(PANDOC_LIB_DIRS)
        env["LD_LIBRARY_PATH"] = (extra + os.pathsep + env["LD_LIBRARY_PATH"]
                                  if env.get("LD_LIBRARY_PATH") else extra)
        args = [str(pandoc), md_path, "-t", ("html5" if fmt == "html" else fmt)]
        if fmt == "html":
            args.append("--standalone")
            if title:
                args.append("--metadata")
                args.append("title=" + title)
        args.append("-o")
        args.append(str(out_path))
        completed = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or f"退出码 {completed.returncode}")[:500]
            return f"pandoc 转换失败：{detail}"
    except subprocess.TimeoutExpired:
        return f"pandoc 转换超时（{timeout} 秒）"
    except Exception as error:
        return str(error)
    finally:
        try:
            os.unlink(md_path)
        except OSError:
            pass
    return None


def _render_pdf(out_path: Path, title: str, content: str) -> str | None:
    try:
        if str(REPORTLAB_VENDOR_DIR) not in sys.path:
            sys.path.insert(0, str(REPORTLAB_VENDOR_DIR))
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate, Spacer
    except Exception as error:
        return f"PDF 渲染库不可用：{error}"
    font_name = "Helvetica"
    for font_path, name in PDF_FONT_CANDIDATES:
        try:
            if font_path.endswith(".ttc"):
                pdfmetrics.registerFont(TTFont(name, font_path, subfontIndex=0))
            else:
                pdfmetrics.registerFont(TTFont(name, font_path))
            font_name = name
            break
        except Exception:
            continue

    def inline(text: str) -> str:
        text = html.escape(text, quote=False)
        text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
        text = re.sub(r"(?<!\*)\*([^*\s][^*]*)\*(?!\*)", r"<i>\1</i>", text)
        return text

    body = ParagraphStyle("body", fontName=font_name, fontSize=11.5, leading=18, spaceAfter=6)
    headings = [ParagraphStyle(f"h{level}", parent=body, fontSize=size, leading=size + 7,
                               spaceBefore=10, spaceAfter=6)
                for level, size in ((1, 20), (2, 16), (3, 13.5), (4, 12))]
    quote_style = ParagraphStyle("quote", parent=body, leftIndent=14,
                                 textColor=colors.HexColor("#555555"))
    bullet_style = ParagraphStyle("bullet", parent=body, leftIndent=16, bulletIndent=4,
                                  bulletFontName=font_name)

    text = content
    if title and not re.match(r"^#\s", text.lstrip()):
        text = f"# {title}\n\n{text}"
    lines = text.replace("\r\n", "\n").split("\n")
    flowables: list = []
    paragraph: list[str] = []
    number = 0

    def flush():
        nonlocal paragraph, number
        if paragraph:
            flowables.append(Paragraph(inline(" ".join(paragraph)), body))
            paragraph = []
        number = 0

    for line in lines:
        stripped = line.strip()
        if not stripped:
            flush()
            continue
        match = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        if match:
            flush()
            flowables.append(Paragraph(inline(match.group(2)), headings[len(match.group(1)) - 1]))
            continue
        if re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", stripped):
            flush()
            flowables.append(Spacer(1, 4))
            flowables.append(HRFlowable(width="100%", thickness=0.7,
                                        color=colors.HexColor("#999999")))
            flowables.append(Spacer(1, 6))
            continue
        match = re.match(r"^[-*+]\s+(.*)$", stripped)
        if match:
            flush()
            flowables.append(Paragraph(inline(match.group(1)), bullet_style, bulletText="•"))
            continue
        match = re.match(r"^(\d+)[.)]\s+(.*)$", stripped)
        if match:
            flush()
            try:
                number = int(match.group(1))
            except ValueError:
                number += 1
            flowables.append(Paragraph(inline(match.group(2)), bullet_style,
                                       bulletText=f"{number}."))
            continue
        match = re.match(r"^>\s?(.*)$", stripped)
        if match:
            flush()
            flowables.append(Paragraph(inline(match.group(1)), quote_style))
            continue
        paragraph.append(stripped)
    flush()

    try:
        document = SimpleDocTemplate(str(out_path), pagesize=A4,
                                     leftMargin=20 * mm, rightMargin=20 * mm,
                                     topMargin=18 * mm, bottomMargin=18 * mm,
                                     title=title or out_path.stem, author="Clavis Agent")
        document.build(flowables)
    except Exception as error:
        return f"PDF 生成失败：{error}"
    return None


def _spawn_open(config: dict, path: str) -> dict:
    result = _niri_action(["spawn", "--", "xdg-open", path], config)
    if result.get("ok"):
        return result
    try:
        subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return {"ok": True, "output": "opened via xdg-open"}
    except Exception as error:
        return {"ok": False, "error": str(error)}


def _create_document(arguments: dict, config: dict) -> dict:
    fmt = str(arguments.get("format") or "").strip().lower()
    if fmt not in ("docx", "pptx", "pdf", "html"):
        return _tool_error("format 必须是 docx、pptx、pdf 或 html")
    content = str(arguments.get("content") or "").strip()
    if not content:
        return _tool_error("缺少文档内容")
    title = str(arguments.get("title") or "").strip()
    try:
        out_path = _document_output_path(str(arguments.get("filename") or ""), fmt)
    except OSError as error:
        return _tool_error(str(error))
    timeout = max(10, min(120, int(_computer_config(config).get("timeout") or 20)))
    if fmt == "pdf":
        error = _render_pdf(out_path, title, content)
    else:
        error = _pandoc_document(fmt, out_path, title, content, timeout)
    if error:
        return _tool_error(error)
    opened = False
    if arguments.get("open"):
        result = _spawn_open(config, str(out_path))
        opened = bool(result.get("ok"))
    return {"ok": True, "output": {"path": str(out_path), "format": fmt,
                                   "bytes": out_path.stat().st_size, "opened": opened}}


def _artifact_kind(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in IMAGE_SUFFIXES:
        return "image"
    if suffix in (".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v"):
        return "video"
    if suffix in (".mp3", ".wav", ".ogg", ".flac", ".m4a", ".opus"):
        return "audio"
    if suffix in (".html", ".htm"):
        return "webpage"
    if suffix in DOCUMENT_SUFFIXES:
        return "document"
    return "file"


def _video_thumbnail(path: Path) -> str | None:
    directory = STATE_DIR / "artifacts"
    directory.mkdir(parents=True, exist_ok=True)
    try:
        digest = hashlib.sha1(f"{path}|{path.stat().st_mtime_ns}".encode()).hexdigest()[:16]
    except OSError:
        return None
    thumb = directory / (digest + ".png")
    if thumb.is_file() and thumb.stat().st_size > 0:
        return str(thumb)
    try:
        subprocess.run(["ffmpeg", "-y", "-ss", "1", "-i", str(path), "-frames:v", "1",
                        "-vf", "scale=480:-2", str(thumb)],
                       capture_output=True, timeout=15)
    except Exception:
        return None
    return str(thumb) if thumb.is_file() and thumb.stat().st_size > 0 else None


def _artifact_entry(path_str: str) -> dict | None:
    raw = str(path_str or "").strip()
    if not raw.startswith("/"):
        return None
    path = Path(raw)
    try:
        if not path.is_file():
            return None
    except OSError:
        return None
    entry = {"name": path.name, "path": str(path), "kind": _artifact_kind(path),
             "bytes": path.stat().st_size}
    if entry["kind"] == "video":
        preview = _video_thumbnail(path)
        if preview:
            entry["preview"] = preview
    elif entry["kind"] == "document":
        excerpt = _extract_document_text(path, 600)
        if excerpt and excerpt.strip():
            entry["excerpt"] = " ".join(excerpt.split())[:600]
    elif entry["kind"] == "webpage":
        entry.update(_webpage_preview(path))
    return entry


def _webpage_preview(path: Path) -> dict:
    try:
        data = path.read_bytes()[:200_000]
    except OSError:
        return {}
    text = data.decode("utf-8", "replace")
    title = ""
    match = re.search(r"<title[^>]*>(.*?)</title>", text, re.S | re.I)
    if match:
        title = " ".join(re.sub(r"<[^>]+>", " ", match.group(1)).split())
    body = text
    body_match = re.search(r"<body[^>]*>(.*)</body>", text, re.S | re.I)
    if body_match:
        body = body_match.group(1)
    body = re.sub(r"(?is)<(script|style|svg)[^>]*>.*?</\1>", " ", body)
    body = re.sub(r"(?is)</?(html|head|body|meta|link|title|!doctype)[^>]*>", " ", body)
    body = re.sub(r'(?is)<h1[^>]*class="title"[^>]*>.*?</h1>', " ", body)
    if not title:
        for tag in ("h1", "h2"):
            match = re.search(rf"<{tag}[^>]*>(.*?)</{tag}>", body, re.S | re.I)
            if match:
                title = " ".join(re.sub(r"<[^>]+>", " ", match.group(1)).split())
                break
    return {"title": title or path.stem, "html": body.strip()[:32_000]}


_REPLY_PATH_RE = re.compile(
    r"(?<![\w:/.~])(?:file://)?(?:~/|/(?!/))[^\s\"'<>()\[\]{}`|，。；！？、：”“‘’]+")


def _reply_files(reply: str, artifacts: list[dict]) -> list[dict]:
    """Find existing local files mentioned in the reply text (for click-to-open chips)."""
    seen = {str(item.get("path") or "") for item in artifacts if isinstance(item, dict)}
    files = []
    for match in _REPLY_PATH_RE.finditer(str(reply or "")):
        raw = match.group(0).rstrip(".,;:!?)]}>\"'")
        if raw.startswith("file://"):
            raw = raw[7:]
        if not raw or len(raw) < 4:
            continue
        path = Path(raw).expanduser()
        try:
            if not path.is_file():
                continue
            resolved = str(path.resolve())
            if resolved in seen:
                continue
            seen.add(resolved)
            files.append({"name": path.name, "path": resolved})
        except OSError:
            continue
        if len(files) >= 8:
            break
    return files


def _collect_artifacts(result, seen: set) -> list[dict]:
    if not isinstance(result, dict):
        return []
    output = result.get("output")
    candidates = []
    if isinstance(output, dict) and output.get("path"):
        candidates.append(output["path"])
    elif isinstance(output, list):
        candidates.extend(item.get("path") for item in output
                          if isinstance(item, dict) and item.get("path"))
    entries = []
    for candidate in candidates:
        entry = _artifact_entry(candidate)
        if entry and entry["path"] not in seen:
            seen.add(entry["path"])
            entries.append(entry)
    return entries


WEB_UA = ("Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def _html_to_text(data: bytes, limit: int) -> str:
    charset = "utf-8"
    head = data[:4096].lower()
    match = re.search(rb'charset=["\']?([a-z0-9_-]+)', head)
    if match:
        charset = match.group(1).decode("ascii", "replace")
    text = data.decode(charset, "replace")
    text = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"(?i)<(br|/p|/div|/li|/h[1-6]|/tr)[^>]*>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t\x0c]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()[:limit]


def _http_get(url: str, timeout: int, max_bytes: int = 2_000_000):
    request = urllib.request.Request(url, headers={
        "User-Agent": WEB_UA,
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.7",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    })
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(max_bytes)


def _web_search(query: str, limit: int) -> list[dict]:
    quoted = urllib.parse.quote(query)
    results = []
    try:
        page = _http_get(f"https://cn.bing.com/search?q={quoted}&count={max(3, limit)}", 12)
        for item in re.findall(r'<li class="b_algo".*?</li>', page.decode("utf-8", "replace"), re.S):
            link = re.search(r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', item, re.S)
            if not link:
                continue
            title = html.unescape(re.sub(r"<[^>]+>", "", link.group(2))).strip()
            snippet_match = re.search(r'<p[^>]*>(.*?)</p>', item, re.S)
            snippet = html.unescape(re.sub(r"<[^>]+>", "", snippet_match.group(1))).strip() \
                if snippet_match else ""
            results.append({"title": title, "url": link.group(1), "snippet": snippet[:300]})
            if len(results) >= limit:
                break
    except Exception:
        results = []
    if results:
        return results
    try:
        page = _http_get(f"https://www.baidu.com/s?wd={quoted}&rn={max(3, limit)}", 12)
        page_text = page.decode("utf-8", "replace")
        for container in re.findall(r'<div class="result[^"]*".*?(?=<div class="result|<div id="page")',
                                    page_text, re.S):
            link = re.search(r'<h3[^>]*>.*?<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', container, re.S)
            if not link:
                continue
            title = html.unescape(re.sub(r"<[^>]+>", "", link.group(2))).strip()
            body = html.unescape(re.sub(r"<[^>]+>", " ", container))
            body = re.sub(r"\s+", " ", body).strip()
            snippet = body[len(title):].strip()[:300] if body.startswith(title) else body[:300]
            results.append({"title": title, "url": link.group(1), "snippet": snippet})
            if len(results) >= limit:
                break
    except Exception:
        pass
    return results


def _read_url(url: str) -> tuple[str, str, int]:
    """Fetch a user-supplied URL under the outbound security policy."""
    security = _security_config()
    egress = security.get("egress") if isinstance(security.get("egress"), dict) else {}
    allowlist = egress.get("allowlist")
    if not isinstance(allowlist, list):
        allowlist = None
    result = safe_fetch(
        url, timeout=20, max_bytes=2_000_000, user_agent=WEB_UA,
        allow_private=bool(egress.get("allow_private", False)),
        allowed_hosts=allowlist,
    )
    data = result.body
    head = data[:512].lower()
    if b"<html" in head or b"<!doctype" in head or b"<body" in head:
        text = _html_to_text(data, 200_000)
    else:
        text = data.decode("utf-8", "replace")[:200_000]
    return result.final_url, text, len(data)


SKILLS_DIR = Path(os.environ.get(
    "CLAVIS_AGENT_SKILLS", str(Path.home() / ".local/share/clavis-agent/skills")))
































_MCP_RUNTIME: McpRuntime | None = None
_MCP_RUNTIME_LOCK = threading.Lock()


def mcp_runtime() -> McpRuntime:
    global _MCP_RUNTIME
    with _MCP_RUNTIME_LOCK:
        if _MCP_RUNTIME is None:
            _MCP_RUNTIME = McpRuntime(
                STATE_DIR, tool_error=_tool_error, web_ua=WEB_UA,
                sandbox=SandboxManager(config_provider=load_config))
        return _MCP_RUNTIME


def _mcp_config(config: dict) -> dict:
    return mcp_runtime().config(config)


def _mcp_servers_config(config: dict) -> dict:
    return mcp_runtime().servers(config)


def _mcp_shutdown(name: str) -> None:
    mcp_runtime().shutdown(name)


def _mcp_refresh(name: str, config: dict) -> dict:
    return mcp_runtime().refresh(name, config)


def _mcp_all_tools(config: dict, wait: float = 6.0) -> list[dict]:
    return mcp_runtime().all_tools(config, wait)


def _mcp_call_tool(config: dict, full_name: str, arguments: dict) -> dict:
    return mcp_runtime().call_tool(config, full_name, arguments)


def _mcp_tools_payload() -> list[dict]:
    return mcp_runtime().tools_payload()


def _mcp_status(config: dict) -> list[dict]:
    return mcp_runtime().status(config)


def _mcp_summary(config: dict) -> list[dict]:
    return mcp_runtime().summary(config)


def _skill_dirs(config: dict) -> list[Path]:
    dirs = [SKILLS_DIR]
    for raw in _skills_config(config).get("extra_dirs") or []:
        path = Path(str(raw)).expanduser()
        if path.is_dir() and path not in dirs:
            dirs.append(path)
    return dirs


def _skills_config(config: dict) -> dict:
    value = config.get("skills")
    return value if isinstance(value, dict) else {}


def _parse_skill_markdown(path: Path) -> tuple[dict, str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        return {}, str(error)
    meta = {}
    body = text
    match = re.match(r"\A---\s*\n(.*?)\n---\s*\n?", text, re.S)
    if match:
        for line in match.group(1).splitlines():
            item = line.split(":", 1)
            if len(item) == 2 and item[0].strip() and item[1].strip():
                meta[item[0].strip()] = item[1].strip().strip('"').strip("'")
        body = text[match.end():]
    return meta, body.strip()


def _discover_skills(config: dict) -> list[dict]:
    disabled = set(_skills_config(config).get("disabled") or [])
    skills = []
    seen = set()
    for base in _skill_dirs(config):
        try:
            children = sorted(base.iterdir())
        except OSError:
            continue
        for child in children:
            if not child.is_dir():
                continue
            skill_file = child / "SKILL.md"
            if not skill_file.is_file():
                continue
            meta, _body = _parse_skill_markdown(skill_file)
            name = str(meta.get("name") or child.name)
            if name in seen:
                continue
            seen.add(name)
            skills.append({"name": name, "description": str(meta.get("description") or ""),
                           "dir": str(child), "enabled": name not in disabled,
                           "source": str(base)})
    return skills


def _skill_resources(directory: Path) -> list[str]:
    names = []
    try:
        for path in sorted(directory.rglob("*")):
            if path.is_file() and path.name != "SKILL.md":
                names.append(str(path.relative_to(directory)))
    except OSError:
        pass
    return names[:20]




def _apply_mcp_set(name: str, cfg) -> tuple[bool, str]:
    """Add, update or remove (cfg=None) an MCP server and persist the config."""
    with LOCK:
        config = load_config()
        servers = _mcp_servers_config(config)
        if cfg is None:
            if name not in servers:
                return False, "没有这个 MCP 服务器：" + name
            servers.pop(name, None)
            config.setdefault("mcp", {})["servers"] = servers
            save_config(config)
            _mcp_shutdown(name)
            return True, ""
        current = servers.get(name) if isinstance(servers.get(name), dict) else {}
        merged = deep_merge(current, cfg if isinstance(cfg, dict) else {})
        merged["enabled"] = merged.get("enabled", True)
        if not str(merged.get("command") or "").strip() \
                and not str(merged.get("url") or "").strip():
            return False, "需要提供 command 或 url"
        servers[name] = merged
        config.setdefault("mcp", {})["servers"] = servers
        save_config(config)
        if merged.get("enabled") is False:
            _mcp_shutdown(name)
        else:
            threading.Thread(target=_mcp_refresh, args=(name, load_config()),
                             daemon=True).start()
    return True, ""


def _skill_create(name: str, description: str, content: str) -> tuple[bool, str]:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,40}", name):
        return False, "名称只能用小写字母、数字、连字符或下划线（2-41 字符）"
    if not str(content or "").strip():
        return False, "缺少技能内容"
    directory = SKILLS_DIR / name
    if (directory / "SKILL.md").exists():
        return False, "同名技能已存在：" + name
    try:
        directory.mkdir(parents=True, exist_ok=True)
        front = [f"name: {name}"]
        if str(description or "").strip():
            front.append(f"description: {str(description).strip()}")
        (directory / "SKILL.md").write_text(
            "---\n" + "\n".join(front) + "\n---\n\n" + str(content).strip() + "\n",
            encoding="utf-8")
        os.chmod(directory / "SKILL.md", 0o600)
    except OSError as error:
        return False, str(error)
    return True, ""


def _skill_update(name: str, description, content) -> tuple[bool, str]:
    skill_file = SKILLS_DIR / name / "SKILL.md"
    if not skill_file.is_file():
        return False, "默认技能目录里没有这个技能：" + name
    meta, body = _parse_skill_markdown(skill_file)
    new_desc = str(meta.get("description") or "") if description is None else str(description).strip()
    new_body = body if content is None else str(content).strip()
    if not new_body.strip():
        return False, "技能内容不能为空"
    try:
        front = [f"name: {name}"]
        if new_desc:
            front.append(f"description: {new_desc}")
        skill_file.write_text(
            "---\n" + "\n".join(front) + "\n---\n\n" + new_body.strip() + "\n",
            encoding="utf-8")
        os.chmod(skill_file, 0o600)
    except OSError as error:
        return False, str(error)
    return True, ""


def _skill_delete(name: str) -> tuple[bool, str]:
    base = SKILLS_DIR.resolve()
    directory = (SKILLS_DIR / name).resolve()
    if not str(directory).startswith(str(base) + os.sep):
        return False, "只能删除默认技能目录中的技能"
    if not (directory / "SKILL.md").is_file():
        return False, "默认技能目录里没有这个技能：" + name
    try:
        shutil.rmtree(directory)
    except OSError as error:
        return False, str(error)
    with LOCK:
        config = load_config()
        skills_cfg = _skills_config(config)
        skills_cfg["disabled"] = [item for item in (skills_cfg.get("disabled") or [])
                                  if item != name]
        config["skills"] = skills_cfg
        save_config(config)
    return True, ""


def _skill_set_enabled(name: str, enabled: bool) -> tuple[bool, str]:
    if not any(item["name"] == name for item in _discover_skills(load_config())):
        return False, "没有这个技能：" + name
    with LOCK:
        config = load_config()
        skills_cfg = _skills_config(config)
        disabled = [item for item in (skills_cfg.get("disabled") or []) if item != name]
        if not enabled:
            disabled.append(name)
        skills_cfg["disabled"] = disabled
        config["skills"] = skills_cfg
        save_config(config)
    return True, ""


def _manage_mcp(arguments: dict) -> dict:
    action = str(arguments.get("action") or "").strip().lower()
    if action == "list":
        return {"ok": True, "output": {"servers": _mcp_summary(load_config())}}
    if action not in ("add", "update", "remove", "delete", "enable", "disable"):
        return _tool_error("action 必须是 list/add/update/remove/enable/disable")
    name = str(arguments.get("name") or "").strip()
    if not name or len(name) > 64:
        return _tool_error("缺少有效的服务器名称")
    if action in ("remove", "delete"):
        ok, error = _apply_mcp_set(name, None)
    elif action in ("enable", "disable"):
        ok, error = _apply_mcp_set(name, {"enabled": action == "enable"})
    else:
        cfg = {}
        for key in ("command", "url"):
            if key in arguments and str(arguments.get(key) or "").strip():
                cfg[key] = str(arguments.get(key)).strip()
        args = arguments.get("args")
        if isinstance(args, list):
            cfg["args"] = [str(item) for item in args]
        env = arguments.get("env")
        if isinstance(env, dict):
            cfg["env"] = {str(key): str(value) for key, value in env.items()}
        if "enabled" in arguments:
            cfg["enabled"] = bool(arguments.get("enabled"))
        ok, error = _apply_mcp_set(name, cfg)
    if not ok:
        return _tool_error(error)
    return {"ok": True, "output": {"servers": _mcp_summary(load_config())}}


def _manage_skill(arguments: dict) -> dict:
    action = str(arguments.get("action") or "").strip().lower()
    if action == "list":
        return {"ok": True, "output": {"skills": _discover_skills(load_config())}}
    name = str(arguments.get("name") or "").strip()
    if not name:
        return _tool_error("缺少技能名称")
    if action == "create":
        ok, error = _skill_create(name, str(arguments.get("description") or ""),
                                  str(arguments.get("content") or ""))
    elif action == "update":
        ok, error = _skill_update(name, arguments.get("description"),
                                  arguments.get("content"))
    elif action in ("remove", "delete"):
        ok, error = _skill_delete(name)
    elif action in ("enable", "disable"):
        ok, error = _skill_set_enabled(name, action == "enable")
    else:
        return _tool_error("action 必须是 list/create/update/remove/enable/disable")
    if not ok:
        return _tool_error(error)
    return {"ok": True, "output": {"skills": [
        {"name": item["name"], "description": item["description"], "enabled": item["enabled"]}
        for item in _discover_skills(load_config())]}}


def _try_platform(method: str, *args: object, **kwargs: object) -> dict | None:
    """Prefer the real platform adapter; return None to use the legacy helper."""
    try:
        bridge = PlatformToolBridge(aif_runtime().platform)
        result = getattr(bridge, method)(*args, **kwargs)
        if isinstance(result, dict) and result.get("ok"):
            return result
    except Exception:
        pass
    return None





class UpstreamError(RuntimeError):
    """Provider failure that keeps the HTTP status so callers can react to it."""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = int(status or 0)








_OCR_GROUNDING_CACHE: dict = {"ts": 0.0, "key": "", "boxes": []}
_OCR_GROUNDING_LOCK = threading.Lock()


def _prepare_vision_image(path: str) -> tuple[str, float, float, int, int]:
    prepared, original_w, original_h = _prepare_ocr_image(path, max_dim=384)
    if not original_w or not original_h:
        return prepared, 1.0, 1.0
    try:
        from PIL import Image
        with Image.open(prepared) as image:
            width, height = image.size
    except Exception:
        return prepared, 1.0, 1.0
    return (prepared, original_w / max(1, width), original_h / max(1, height),
            width, height)


def _android_vision_detect(path: str, width: int, height: int) -> list[dict]:
    config = load_config()
    grounding_cfg = (config.get("grounding")
                     if isinstance(config.get("grounding"), dict) else {})
    if grounding_cfg.get("vision") is not True:
        return []
    detector = VisionControlDetector(
        provider_getter=_vision_provider,
        capture=lambda: {"ok": True, "path": path},
        prepare=_prepare_vision_image,
        screen_size=lambda: (int(width), int(height)))
    return detector.detect()


def _desktop_vision_grounding():
    config = load_config()
    grounding_cfg = (config.get("grounding")
                     if isinstance(config.get("grounding"), dict) else {})
    if grounding_cfg.get("vision") is not True:
        return None

    def geometry() -> tuple[int, int]:
        info = _focused_output_geometry(config)
        return int(info.get("width") or 0), int(info.get("height") or 0)

    def capture() -> dict:
        width, height = geometry()
        if width <= 0 or height <= 0:
            return {}
        info = _focused_output_geometry(config)
        return _screen_capture().capture(
            f"{width}x{height}+{int(info.get('x') or 0)}+{int(info.get('y') or 0)}",
            label="grounding-vision")

    detector = VisionControlDetector(provider_getter=_vision_provider,
                                     capture=capture,
                                     prepare=_prepare_vision_image,
                                     screen_size=geometry)
    return VisionGrounding(detector.detect)


def _desktop_ocr_boxes() -> list[dict]:
    """OCR the focused output and return screen-space text boxes.

    Cached briefly because a grounding lookup may be followed by an action and
    a verification observation within the same second.
    """
    config = load_config()
    geometry = _focused_output_geometry(config)
    key = f"{geometry.get('name')}|{geometry.get('width')}x{geometry.get('height')}"
    now = time.time()
    with _OCR_GROUNDING_LOCK:
        if _OCR_GROUNDING_CACHE["key"] == key and now - float(
                _OCR_GROUNDING_CACHE["ts"] or 0) < 15:
            return list(_OCR_GROUNDING_CACHE["boxes"])
    width, height = int(geometry.get("width") or 0), int(geometry.get("height") or 0)
    if width <= 0 or height <= 0:
        return []
    capture = _screen_capture().capture(
        f"{width}x{height}+{int(geometry.get('x') or 0)}+{int(geometry.get('y') or 0)}",
        label="grounding")
    if not capture.get("ok"):
        return []
    prepared = _prepare_ocr_image(str(capture["path"]))
    try:
        raw, _pages = _deepseek_ocr(config, Path(prepared[0]), "rich_layout_recognition")
        blocks = parse_blocks(raw)
    except Exception:
        return []
    if not blocks:
        return []
    prepared_w, prepared_h = width, height
    try:
        from PIL import Image
        with Image.open(prepared[0]) as image:
            prepared_w, prepared_h = image.size
    except Exception:
        pass
    sx = width / max(1, prepared_w)
    sy = height / max(1, prepared_h)
    ox, oy = int(geometry.get("x") or 0), int(geometry.get("y") or 0)
    boxes = []
    for block in blocks[:80]:
        x1, y1, x2, y2 = (float(block.get(key, 0)) for key in ("x1", "y1", "x2", "y2"))
        boxes.append({
            "text": str(block.get("text") or ""),
            "bounds": (int(x1 * sx) + ox, int(y1 * sy) + oy,
                       max(1, int((x2 - x1) * sx)), max(1, int((y2 - y1) * sy))),
            "confidence": 0.55,
            "source": "ocr",
        })
    with _OCR_GROUNDING_LOCK:
        _OCR_GROUNDING_CACHE.update({"ts": now, "key": key, "boxes": boxes})
    return boxes


def _niri_windows(config: dict) -> list[dict]:
    result = _niri_json(["windows"], config)
    if not result.get("ok"):
        return []
    try:
        value = json.loads(result.get("output") or "[]")
        return [item for item in value if isinstance(item, dict)]
    except (TypeError, ValueError):
        return []


def _tool_services() -> ToolServices:
    """Explicit dependencies for the extracted platform tool port."""
    return ToolServices(
        error=_tool_error,
        computer_config=_computer_config,
        platform_call=_try_platform,
        niri_json=_niri_json,
        niri_action=_niri_action,
        run_command=_run_command,
        stream_command=_run_streaming_command,
        read_focused_text=_read_focused_app_text,
        search_installed_apps=search_installed_apps,
        web_search=_web_search,
        read_url=_read_url,
        create_document=_create_document,
        discover_skills=_discover_skills,
        parse_skill_markdown=_parse_skill_markdown,
        skill_resources=_skill_resources,
        manage_mcp=_manage_mcp,
        manage_skill=_manage_skill,
        mcp_config=_mcp_config,
        mcp_allowed=lambda name, cfg: ExtensionPolicy(lambda: cfg).allows(name),
        mcp_call=_mcp_call_tool,
        parse_arguments=_parse_tool_arguments,
        session_attachments=lambda sid: _SESSION_ATTACHMENTS.get(str(sid or ""), set()),
        android_ui_nodes=_android_ui_nodes,
        android_tap_node=_android_tap_node,
        android_find_node=_android_find_node,
        android_screenshot=_android_screenshot,
        android_semantic=_android_semantic,
        adb=_adb,
        android_apps=android_apps,
        android_keycodes=ANDROID_KEYCODES,
        audio_devices=_audio_devices,
        image_analyzer=_image_analyzer,
        screen_capture=_screen_capture,
        section_enabled=_section_enabled,
        translation_service=_translation_service,
        app_task=_app_task,
        document_annotator=_document_annotator,
        hide_annotations=_hide_annotations_for_capture,
        publish_annotation=_publish_annotation,
        transfer_manager=_transfer_manager,
        office_collaboration=_office_collaboration,
        office_image_editor=_office_image_editor,
        attachment_path=_attachment_path,
        deepseek_ocr=_deepseek_ocr,
        deepseek_ready=_deepseek_ready,
        extract_document_text=_extract_document_text,
        state_dir=STATE_DIR,
        cloud_document_suffixes=CLOUD_DOCUMENT_SUFFIXES,
        document_suffixes=DOCUMENT_SUFFIXES,
        grounding=LinuxGrounding(
            windows=lambda: _niri_windows(load_config()),
            a11y=lambda: a11y_observe(limit=200),
            ocr_boxes=_desktop_ocr_boxes,
            vision=_desktop_vision_grounding()),
        delegate_subagents=lambda goal, specs, **kwargs: aif_runtime().delegate_subagents(goal, specs, **kwargs),
    )


_ARTIFACT_STORE: ArtifactStore | None = None


def _artifact_store() -> ArtifactStore:
    global _ARTIFACT_STORE
    if _ARTIFACT_STORE is None:
        _ARTIFACT_STORE = ArtifactStore(STATE_DIR / "aif.sqlite3")
    return _ARTIFACT_STORE


_TOOL_PORT = ToolPortDependencies(
    catalog_specs=_tool_catalog_specs,
    catalog_services=_tool_catalog_services,
    computer_config=_computer_config,
    artifacts=_artifact_store,
    platform_execute=_execute_platform_tool,
    tool_services=_tool_services,
)


def _execute_tool(name: str, arguments: dict, config: dict, session_id: str = "") -> dict:
    """Compatibility entry point; implementation lives in the tool port."""
    return _tool_port_execute(_TOOL_PORT, name, arguments, config, session_id)


MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_TOTAL_ATTACHMENT_BYTES = 40 * 1024 * 1024
INLINE_TEXT_LIMIT = 200 * 1024
MAX_ATTACHMENTS = 8
IMAGE_SUFFIXES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                  ".webp": "image/webp", ".gif": "image/gif"}
TEXT_SUFFIXES = {".txt", ".md", ".markdown", ".json", ".jsonl", ".yaml", ".yml", ".toml",
                 ".ini", ".cfg", ".conf", ".csv", ".tsv", ".log", ".xml", ".html", ".htm",
                 ".css", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".py", ".pyi", ".sh",
                 ".bash", ".zsh", ".fish", ".c", ".h", ".cc", ".cpp", ".hpp", ".cxx", ".java",
                 ".kt", ".kts", ".swift", ".rs", ".go", ".rb", ".php", ".pl", ".lua", ".sql",
                 ".r", ".dart", ".vue", ".svelte", ".qml", ".cmake", ".gradle", ".qrc", ".ui",
                 ".diff", ".patch", ".properties", ".service", ".desktop", ".gitignore"}
TEXT_MIMES = {"application/json", "application/xml", "application/javascript",
              "application/x-yaml", "application/toml", "application/x-sh", "application/sql"}
_SESSION_ATTACHMENTS: dict[str, set] = {}


PYPDF_VENDOR_DIR = Path(os.environ.get(
    "CLAVIS_AGENT_PYPDF", str(Path.home() / ".local/share/clavis-agent/vendor/pypdf")))
REPORTLAB_VENDOR_DIR = Path(os.environ.get(
    "CLAVIS_AGENT_REPORTLAB", str(Path.home() / ".local/share/clavis-agent/vendor/reportlab")))
DOCUMENT_SUFFIXES = {".pdf", ".docx", ".pptx", ".xlsx", ".xls"}
CLOUD_DOCUMENT_SUFFIXES = {".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xlsx", ".xls"}
PANDOC_ROOT = Path(os.environ.get(
    "CLAVIS_PANDOC_ROOT", str(Path.home() / ".local/clavis-voice/pandoc")))
PANDOC_BIN = Path(os.environ.get(
    "CLAVIS_PANDOC_BIN", str(PANDOC_ROOT / "usr/bin/pandoc")))
_PANDOC_ARCH = platform.machine() or "aarch64"
PANDOC_LIB_DIRS = [str(PANDOC_ROOT / "usr/lib" / f"{_PANDOC_ARCH}-linux-gnu"),
                   str(PANDOC_ROOT / "lib" / f"{_PANDOC_ARCH}-linux-gnu")]
PDF_FONT_CANDIDATES = [
    ("/usr/share/fonts/truetype/winfonts/NotoSansSC-VF.ttf", "NotoSC"),
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", "NotoCJK"),
]


def _xml_text_nodes(data: bytes, limit: int) -> str:
    text = data.decode("utf-8", "replace")
    chunks = re.split(r"</w:p>|</a:p>|<w:br[^>]*/>", text)
    lines = []
    total = 0
    for chunk in chunks:
        pieces = re.findall(r"<(?:w:t|a:t)[^>]*>([^<]*)</(?:w:t|a:t)>", chunk)
        if not pieces:
            continue
        line = html.unescape("".join(pieces)).strip()
        if line:
            lines.append(line)
            total += len(line)
            if total >= limit:
                break
    if lines:
        return "\n".join(lines)[:limit]
    stripped = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"[ \t\x0c]+", " ", stripped)[:limit]


def _extract_pdf(path: Path, limit: int) -> str | None:
    if str(PYPDF_VENDOR_DIR) not in sys.path:
        sys.path.insert(0, str(PYPDF_VENDOR_DIR))
    try:
        import pypdf
        reader = pypdf.PdfReader(str(path))
        pages = []
        for index, page in enumerate(reader.pages):
            text = (page.extract_text() or "").strip()
            if text:
                pages.append(text)
            if sum(len(item) for item in pages) >= limit:
                break
        return "\n\n".join(pages)[:limit] if pages else None
    except Exception:
        return None


def _extract_xls(path: Path, limit: int) -> str | None:
    """Legacy .xls workbook extraction (xlrd is bundled in the local venv)."""
    try:
        import xlrd
        book = xlrd.open_workbook(str(path), on_demand=True)
        parts = []
        for sheet in book.sheets():
            rows = []
            for row_index in range(sheet.nrows):
                values = []
                for cell in sheet.row(row_index):
                    value = cell.value
                    if isinstance(value, float) and value.is_integer():
                        value = int(value)
                    text = str(value).strip()
                    if text:
                        values.append(text)
                if values:
                    rows.append("\t".join(values))
            if rows:
                parts.append(f"[Sheet: {sheet.name}]\n" + "\n".join(rows))
            if sum(len(part) for part in parts) >= limit:
                break
        return "\n\n".join(parts)[:limit] or None
    except Exception:
        return None


def _extract_document_text(path: Path, limit: int) -> str | None:
    suffix = path.suffix.lower()
    if suffix == ".xls":
        return _extract_xls(path, limit)
    try:
        if suffix == ".pdf":
            return _extract_pdf(path, limit)
        with zipfile.ZipFile(path) as archive:
            if suffix == ".docx":
                return _xml_text_nodes(archive.read("word/document.xml"), limit) or None
            if suffix == ".pptx":
                slides = sorted(name for name in archive.namelist()
                                if re.fullmatch(r"ppt/slides/slide\d+\.xml", name))
                parts = []
                for index, slide in enumerate(slides, 1):
                    text = _xml_text_nodes(archive.read(slide), limit // max(1, len(slides)))
                    if text.strip():
                        parts.append(f"[Slide {index}] {text.strip()}")
                return "\n".join(parts)[:limit] if parts else None
            if suffix == ".xlsx":
                return _xml_text_nodes(archive.read("xl/sharedStrings.xml"), limit) or None
    except Exception:
        return None
    return None


def _attachment_path(raw: str) -> Path:
    value = str(raw or "").strip()
    if value.startswith("file://"):
        value = urllib.parse.unquote(value[len("file://"):])
    return Path(value).expanduser()


def _documents_config(config: dict) -> dict:
    value = config.get("documents") if isinstance(config, dict) else None
    return value if isinstance(value, dict) else {}


def _parse_document(config: dict, path: Path) -> dict:
    """Parse a document, preferring the DeepSeek Files API over local extraction.

    Returns a dict with either a `file_id` (cloud parsed, referenced by id in
    the chat request) or inline `text`. An empty dict means "no text found".
    """
    settings = _documents_config(config)
    mode = str(settings.get("mode") or "auto").strip().lower()
    purpose = str(settings.get("ocr_purpose") or "text_recognition").strip().lower()
    if purpose not in ("text_recognition", "rich_layout_recognition"):
        purpose = "text_recognition"
    if mode in ("auto", "deepseek") and _deepseek_ready(config):
        try:
            file_id = _deepseek_upload_file(config, path, purpose)
            if file_id:
                return {"file_id": file_id, "source": "deepseek"}
        except Exception:
            if mode == "deepseek":
                raise
    extracted = _extract_document_text(path, INLINE_TEXT_LIMIT)
    if extracted and extracted.strip():
        return {"text": extracted, "source": "local"}
    # No text layer: this is usually a scanned document, so fall back to OCR.
    if mode in ("auto", "deepseek") and _deepseek_ready(config):
        try:
            text, pages = _deepseek_ocr(config, path, "text_recognition")
            if text.strip():
                return {"text": text[:INLINE_TEXT_LIMIT], "source": "ocr", "pages": pages}
        except Exception:
            pass
    return {}


def _prepare_attachments(raw_attachments, config: dict | None = None, *,
                         metadata_only: bool = False) -> list[dict]:
    if not raw_attachments:
        return []
    if not isinstance(raw_attachments, list):
        raise ValueError("附件格式无效")
    prepared = []
    total = 0
    seen = set()
    for item in raw_attachments[:MAX_ATTACHMENTS]:
        if not isinstance(item, dict):
            continue
        path = _attachment_path(item.get("path") or item.get("url") or "")
        if not str(path):
            continue
        if not path.is_file():
            raise ValueError(f"附件不存在：{path.name}")
        size = path.stat().st_size
        if size > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"附件过大（上限 20MB）：{path.name}")
        total += size
        if total > MAX_TOTAL_ATTACHMENT_BYTES:
            raise ValueError("附件总大小超过 40MB")
        resolved = str(path.resolve())
        if resolved in seen:
            continue
        seen.add(resolved)
        suffix = path.suffix.lower()
        mime = mimetypes.guess_type(path.name)[0] or ""
        entry = {"path": resolved, "name": str(item.get("name") or path.name),
                 "size": size, "mime": mime}
        if metadata_only:
            prepared.append(entry)
            continue
        if suffix in IMAGE_SUFFIXES:
            entry["kind"] = "image"
            entry["mime"] = IMAGE_SUFFIXES[suffix]
            entry["data_uri"] = ("data:" + IMAGE_SUFFIXES[suffix] + ";base64,"
                                 + base64.b64encode(path.read_bytes()).decode("ascii"))
        elif suffix in DOCUMENT_SUFFIXES or suffix in CLOUD_DOCUMENT_SUFFIXES:
            parsed = _parse_document(config or {}, path) if config else {}
            if parsed.get("file_id"):
                entry["kind"] = "document"
                entry["file_id"] = parsed["file_id"]
                entry["source"] = parsed.get("source", "deepseek")
            elif parsed.get("text"):
                entry["kind"] = "document"
                entry["text"] = parsed["text"]
                entry["source"] = parsed.get("source", "local")
            else:
                entry["kind"] = "file"
        elif (suffix in TEXT_SUFFIXES or mime.startswith("text/") or mime in TEXT_MIMES) \
                and size <= INLINE_TEXT_LIMIT:
            raw = path.read_bytes()
            text = ""
            if b"\x00" not in raw[:8192]:
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    try:
                        text = raw.decode("gb18030")
                    except UnicodeDecodeError:
                        text = ""
            if text:
                entry["kind"] = "text"
                entry["text"] = text
            else:
                entry["kind"] = "file"
        else:
            entry["kind"] = "file"
        prepared.append(entry)
    return prepared


def _register_attachments(session_id: str, prepared: list[dict]) -> None:
    if not session_id or not prepared:
        return
    paths = _SESSION_ATTACHMENTS.setdefault(str(session_id), set())
    for item in prepared:
        paths.add(item["path"])
    if len(paths) > 64:
        _SESSION_ATTACHMENTS[str(session_id)] = set(sorted(paths)[-64:])


def _attachment_history_text(message: str, prepared: list[dict]) -> str:
    parts = [message]
    for item in prepared:
        if item["kind"] == "image":
            parts.append(f"[图片附件：{item['name']}]")
        elif item["kind"] == "text":
            parts.append(f"[文件附件：{item['name']}]")
        else:
            parts.append(f"[文件附件：{item['name']} → {item['path']}]")
    return "\n".join(parts)


def _user_content(message: str, prepared: list[dict], style: str):
    text = message
    for item in prepared:
        if item["kind"] == "text":
            text += f"\n\n[附件文件：{item['name']}]\n```\n{item['text']}\n```"
        elif item["kind"] == "document":
            if item.get("file_id"):
                text += f"\n\n[附件文档：{item['name']}（已上传并解析）]"
            else:
                text += f"\n\n[附件文档：{item['name']}（已在本机抽取文本）]\n```\n{item['text']}\n```"
    for item in prepared:
        if item["kind"] == "file":
            text += (f"\n\n[附件文件：{item['name']}（{item['mime'] or 'binary'}，"
                     f"{item['size']} 字节）位于 {item['path']}；可用 read_attachment 工具读取内容]")
    images = [item for item in prepared if item["kind"] == "image"]
    documents = [item for item in prepared
                 if item["kind"] == "document" and item.get("file_id")]
    if not images and not documents:
        return text
    if style == "responses":
        content = [{"type": "input_text", "text": text}]
        for item in images:
            content.append({"type": "input_image", "image_url": item["data_uri"]})
        for item in documents:
            content.append({"type": "input_file", "file_id": item["file_id"]})
        return content
    content = [{"type": "text", "text": text}]
    for item in images:
        content.append({"type": "image_url", "image_url": {"url": item["data_uri"]}})
    for item in documents:
        content.append({"type": "file", "file_id": item["file_id"]})
    return content


MEDIA_PART_TYPES = ("image_url", "input_image", "file", "input_file")




def _content_has_media(content) -> bool:
    if not isinstance(content, list):
        return False
    return any(isinstance(part, dict) and part.get("type") in MEDIA_PART_TYPES
               for part in content)




# ---------------------------------------------------------------------------
# Aether Interaction Framework composition (L2-L7).
#
# The shell still speaks the legacy HTTP contract; everything behind it now
# flows through AIP objects, the capability registry and the cognitive engine.
# ---------------------------------------------------------------------------

_ENVIRONMENT_CACHE: dict = {"at": 0.0, "value": {}}
_ENVIRONMENT_LOCK = threading.Lock()


def _environment_snapshot(config: dict | None = None) -> dict:
    """Structured environment for the perception/intent layers.

    The textual form is still provided to the model; the structured form feeds
    object resolution (windows/apps) and the AIP InteractionContext.
    """
    config = config or load_config()
    now = time.time()
    with _ENVIRONMENT_LOCK:
        cached = _ENVIRONMENT_CACHE.get("value") or {}
        if cached and now - float(_ENVIRONMENT_CACHE.get("at") or 0) < 3.0:
            return dict(cached)
    windows: list[dict] = []
    result = _niri_json(["windows"], config)
    if result.get("ok"):
        try:
            parsed = json.loads(result.get("output") or "[]")
            if isinstance(parsed, list):
                windows = [item for item in parsed if isinstance(item, dict)]
        except ValueError:
            pass
    apps = installed_apps()
    audio = _audio_devices()
    android = _android_environment(config)
    active = next((window for window in windows if window.get("is_focused")
                   or window.get("focused")), {})
    snapshot = {
        "prompt": environment_context(config),
        "windows": windows,
        "installed_apps": apps,
        "audio": audio,
        "android": android,
        "active_window": str(active.get("title") or ""),
        "active_app": str(active.get("app_id") or ""),
        "locale": os.environ.get("LANG") or "zh-CN",
        "timezone": time.strftime("%Z") or "",
        "terminal_env": os.environ.get("XDG_CURRENT_DESKTOP") or "",
    }
    with _ENVIRONMENT_LOCK:
        _ENVIRONMENT_CACHE["at"] = now
        _ENVIRONMENT_CACHE["value"] = snapshot
    return dict(snapshot)


def _approval_target(capability: str, arguments) -> dict | None:
    """Resolve the target again without using the cached model context."""
    config = load_config()
    goal = str(arguments.get("goal") or "").strip()
    app = {}
    backend = ""
    if capability == "app_task":
        backend = _android_ops._app_task_backend(
            android_operator_services(), goal, str(arguments.get("backend") or "auto"))
        if backend == "desktop":
            app = _desktop_app_for(goal) or {}
            if str(app.get("id") or "").startswith("droidloom-"):
                backend = "android"
    if capability == "android_semantic" or backend == "android":
        device = _mobile_device(config)
        if not device:
            return None
        foreground = _mobile_mcp_call("mobile_get_foreground_app", {"device": device})
        active = str(foreground.get("output") or "").strip() if foreground.get("ok") else ""
        if not active:
            return None
        return {"backend": "android", "device": device, "foreground": active,
                "package": _android_package_for(goal) if goal else ""}
    if capability.startswith("android_"):
        serial = android_serial(config)
        if not serial:
            return None
        foreground = _execute_tool("android_current_activity", {}, config)
        active = str(foreground.get("output") or "").strip() if foreground.get("ok") else ""
        return {"backend": "adb", "device": serial, "foreground": active} if active else None
    if (backend == "desktop" or capability.startswith("office_")
            or capability in {"desktop_click", "desktop_move", "type_text", "key_combo",
                              "press_key", "close_window", "read_focused_app_text"}):
        target_id = str(arguments.get("window_id") or "")
        if target_id:
            response = _niri_json(["windows"], config)
            try:
                windows = json.loads(response.get("output") or "[]") if response.get("ok") else []
                window = next((item for item in windows
                               if isinstance(item, dict) and str(item.get("id")) == target_id), {})
            except (ValueError, TypeError):
                window = {}
        else:
            window = _desktop_window_for(config, app) if app else _focused_window_info(config)
        if not window or not window.get("id"):
            if backend == "desktop" and app.get("id") and not target_id:
                return {"backend": "desktop",
                        "socket": str(_graphical_env().get("NIRI_SOCKET") or ""),
                        "app_id": str(app["id"]), "window_id": ""}
            return None
        return {"backend": "desktop", "socket": str(_graphical_env().get("NIRI_SOCKET") or ""),
                "window_id": str(window["id"]), "pid": str(window.get("pid") or ""),
                "app_id": str(window.get("app_id") or app.get("id") or ""),
                "title": str(window.get("title") or "")}
    if capability in ("send_file_to_device", "pull_file_from_device", "receive_files_from_phone"):
        remote = str(arguments.get("device") or "")
        return {"backend": "transfer", "device": remote} if remote else None
    return {"backend": "local", "cwd": os.getcwd()}


def _build_aif_runtime() -> AIFRuntime:
    """Build the AIF runtime once; AgentRuntime owns the instance.

    All ports stay late-bound to this module so the HTTP contract tests can
    patch daemon globals; assembly lives in ``aif.terminal.bootstrap``.
    """
    config = load_config()
    aif_cfg = config.get("aif") if isinstance(config.get("aif"), dict) else {}
    return _bootstrap.build_aif_runtime_from(_bootstrap.AifPorts(
        config_provider=load_config,
        state_dir=STATE_DIR,
        history_load=load_history,
        history_save=save_history,
        specs_provider=lambda cfg, sid: _tool_specs(cfg, sid),
        tool_executor=lambda name, arguments, cfg, sid: _execute_tool(
            name, arguments, cfg, sid),
        environment_provider=lambda: _environment_snapshot(load_config()),
        approval_target=_approval_target,
        prepare_attachments=lambda attachments: _prepare_attachments(
            attachments, load_config()),
        user_content_builder=_user_content,
        attachment_history_text=_attachment_history_text,
        collect_artifacts=_collect_artifacts,
        reply_files=_reply_files,
        register_attachments=_register_attachments,
        review_attachment_metadata=lambda attachments: _prepare_attachments(
            attachments, metadata_only=True),
        tts=lambda text, cfg: _tts_speak(cfg, text),
        perception=_TerminalPerception(),
        max_steps=int(aif_cfg.get("max_steps") or 12),
    ))


_ANNOTATION_STATE: dict = {"revision": 0, "active": False, "summary": "",
                           "highlights": [], "screen": {}, "goal": "",
                           "error": ""}
_ANNOTATION_LOCK = threading.RLock()
_TRACK_STATE: dict = {"screen": "", "profile": None, "image_width": 0,
                      "image_height": 0, "logical_width": 0, "logical_height": 0,
                      "roi": None}
_TRACK_LOCK = threading.RLock()
_VISION_PROVIDER: object | None = None
_VISION_SIGNATURE: tuple = ()




def surface_services() -> SurfaceServices:
    """Explicit dependencies for surface service construction."""
    return SurfaceServices(
        state_dir=STATE_DIR,
        load_config=load_config,
        graphical_env=_graphical_env,
        surface_provider=_surface_provider,
        vision_provider=_vision_provider,
        deepseek_ocr=_deepseek_ocr,
        extract_document_text=_extract_document_text,
        translation_service=_translation_service,
        screen_capture=_screen_capture,
        crop_document_page=_crop_document_page,
        focused_output_geometry=_focused_output_geometry,
        caption_transcribe=_captions_transcribe,
        caption_translate=_caption_translate,
        stop_voice=lambda: _VOICE_STATE.__setitem__("stop", True),
    )


def _writing_service() -> WritingService:
    return _AGENT_RUNTIME.get('surface.writing')




def _document_commands() -> DocumentCommandService:
    return _AGENT_RUNTIME.get('surface.document_commands')




def _office_collaboration() -> OfficeCollaborationService:
    return _AGENT_RUNTIME.get('surface.office')




def _office_image_editor() -> ImageEditService:
    return _AGENT_RUNTIME.get('surface.office_image_editor')




def _screen_capture() -> ScreenCapture:
    return _AGENT_RUNTIME.get('surface.screen_capture')




def _translation_service() -> TranslationService:
    return _AGENT_RUNTIME.get('surface.translation')




def _transfer_manager() -> TransferManager:
    return _AGENT_RUNTIME.get('surface.transfer')


def _caption_source(config: dict, source: str) -> str:
    """Resolve the PipeWire source for captions.

    ``system`` captures the default sink monitor (what the desktop plays),
    ``mic`` captures the configured/default microphone.
    """
    if str(source or "system") != "system":
        return str(_voice_config(config).get("source") or "")
    result = _run_command(["pactl", "get-default-sink"], config)
    name = str(result.get("output") or "").strip() if result.get("ok") else ""
    return (name + ".monitor") if name else ""


def _captions_transcribe(source: str, translate_to: str = "") -> dict:
    config = load_config()
    if _voice_config(config).get("enabled") is False:
        return {"ok": False, "error": "语音输入已在 Agent 设置中关闭"}
    cfg = {**config, "voice": dict(_voice_config(config))}
    voice = cfg["voice"]
    voice["source"] = _caption_source(config, source)
    voice["vad_silence_ms"] = min(500, max(220, int(voice.get("vad_silence_ms") or 450)))
    voice["max_seconds"] = min(8, max(3, int(voice.get("captions_max_seconds")
                                      or voice.get("max_seconds") or 8)))
    result = _voice_listen(cfg)
    if not result.get("ok"):
        message = str(result.get("error") or "没有检测到说话")
        return {"ok": False, "error": message,
                "silent": "没有检测到" in message}
    output = result.get("output") if isinstance(result.get("output"), dict) else {}
    text = str(output.get("text") or "").strip()
    if not text:
        return {"ok": False, "silent": True,
                "partial": str(output.get("partial") or "")}
    return {"ok": True, "text": text, "engine": str(output.get("engine") or ""),
            "partial": ""}


def _caption_translate(text: str, target: str) -> str:
    if not target:
        return ""
    result = _translation_service().translate_text(text, target=target)
    return str(result.get("text") or "")


def _surface_provider():
    runtime = aif_runtime()
    runtime.refresh()
    return runtime.provider()




def _file_analyzer() -> FileAnalysisService:
    return _AGENT_RUNTIME.get('surface.file_analyzer')


def _vision_provider():
    global _VISION_PROVIDER, _VISION_SIGNATURE
    config = load_config()
    vision = config.get("vision") if isinstance(config.get("vision"), dict) else {}
    if vision.get("enabled") is not True:
        return None
    base_url = str(vision.get("base_url") or "").strip()
    model = str(vision.get("model") or "").strip()
    if not base_url or not model:
        return None
    signature = (base_url, model, str(vision.get("api_key") or "")[:12],
                 str(vision.get("provider") or ""), str(vision.get("api_style") or "chat"))
    if signature == _VISION_SIGNATURE and _VISION_PROVIDER is not None:
        return _VISION_PROVIDER
    profile = dict(config)
    profile.update({
        "provider": str(vision.get("provider") or "OpenAI"),
        "base_url": base_url,
        "api_key": str(vision.get("api_key") or ""),
        "model": model,
        "api_style": str(vision.get("api_style") or "chat"),
        "timeout": int(vision.get("timeout") or 120),
    })
    _VISION_PROVIDER = build_provider(profile)
    _VISION_SIGNATURE = signature
    return _VISION_PROVIDER


def _focused_output_geometry(config: dict) -> dict:
    result = _niri_json(["focused-output"], config)
    if not result.get("ok"):
        return {}
    try:
        output = json.loads(result.get("output") or "{}")
        logical = output.get("logical") if isinstance(output, dict) else None
        if not isinstance(logical, dict):
            return {}
        return {
            "name": str(output.get("name") or ""),
            "x": int(logical.get("x") or 0),
            "y": int(logical.get("y") or 0),
            "width": int(logical.get("width") or 0),
            "height": int(logical.get("height") or 0),
        }
    except (ValueError, TypeError):
        return {}


def _focused_window_geometry(config: dict) -> dict:
    """Capture just the focused document window when Niri can describe it."""
    output = _focused_output_geometry(config)
    result = _niri_json(["focused-window"], config)
    if not result.get("ok"):
        return output
    try:
        window = json.loads(result.get("output") or "{}")
        if not isinstance(window, dict):
            return output
        layout = window.get("layout") if isinstance(window.get("layout"), dict) else {}
        size = layout.get("window_size") or window.get("window_size") or []
        pos = layout.get("tile_pos_in_workspace_view") or []
        if len(size) < 2 or len(pos) < 2:
            return output
        width = int(size[0])
        height = int(size[1])
        if width <= 0 or height <= 0:
            return output
        return {
            "name": str(output.get("name") or ""),
            "x": int(output.get("x") or 0) + int(pos[0]),
            "y": int(output.get("y") or 0) + int(pos[1]),
            "width": width,
            "height": height,
            "screen_x": int(output.get("x") or 0),
            "screen_y": int(output.get("y") or 0),
            "screen_width": int(output.get("width") or width),
            "screen_height": int(output.get("height") or height),
        }
    except (ValueError, TypeError):
        return output


def _bright_run(profile, threshold: float, minimum: float) -> tuple[int, int] | None:
    best = None
    start = None
    for index, value in enumerate(profile):
        if value >= threshold and start is None:
            start = index
        elif value < threshold and start is not None:
            if best is None or index - start > best[1] - best[0]:
                best = (start, index)
            start = None
    if start is not None and (best is None or len(profile) - start > best[1] - best[0]):
        best = (start, len(profile))
    if best is None or (best[1] - best[0]) < max(1, int(minimum * len(profile))):
        return None
    return best


def _crop_document_page(path_str: str, *, save: bool = True) -> dict:
    """Crop the bright page area so PDFs do not highlight their thumbnail sidebar."""
    try:
        from PIL import Image
        import numpy as np
    except Exception:
        return {}
    try:
        image = Image.open(path_str)
        width, height = image.size
        if width < 80 or height < 80:
            return {}
        scale = min(1.0, 600.0 / max(width, height))
        small_width = max(1, int(width * scale))
        small_height = max(1, int(height * scale))
        gray = image.convert("L").resize((small_width, small_height))
        bright = np.asarray(gray) > 220
        columns = bright.mean(axis=0)
        rows = bright.mean(axis=1)
        column_kernel = max(5, small_width // 60)
        row_kernel = max(5, small_height // 50)
        columns = np.convolve(columns, np.ones(column_kernel) / column_kernel, mode="same")
        rows = np.convolve(rows, np.ones(row_kernel) / row_kernel, mode="same")
        x_run = _bright_run(columns, 0.30, 0.25)
        y_run = _bright_run(rows, 0.25, 0.20)
        if x_run is None or y_run is None:
            return {}
        x0, x1 = x_run
        y0, y1 = y_run
        crop_x = max(0, int(x0 / small_width * width) - 12)
        crop_y = max(0, int(y0 / small_height * height) - 12)
        crop_w = min(width - crop_x, int((x1 - x0) / small_width * width) + 24)
        crop_h = min(height - crop_y, int((y1 - y0) / small_height * height) + 24)
        # WPS/LibreOffice ribbons are bright enough to be mistaken for page
        # content.  Drop the top chrome and the bottom status bar.
        top_margin = int(height * 0.12)
        if crop_y < top_margin:
            crop_h = max(40, crop_h - (top_margin - crop_y))
            crop_y = top_margin
        bottom_limit = int(height * 0.92)
        if crop_y + crop_h > bottom_limit:
            crop_h = max(40, bottom_limit - crop_y)
        if crop_w < width * 0.3 or crop_h < height * 0.2:
            return {}
        if crop_w >= width * 0.97 and crop_h >= height * 0.97:
            return {}
        fractions = {"fx": crop_x / width, "fy": crop_y / height,
                     "fw": crop_w / width, "fh": crop_h / height,
                     "x": crop_x, "y": crop_y, "width": crop_w, "height": crop_h}
        if not save:
            return fractions
        output = Path(path_str).with_name(Path(path_str).stem + "-page.png")
        image.crop((crop_x, crop_y, crop_x + crop_w, crop_y + crop_h)).save(output)
        try:
            os.chmod(output, 0o600)
        except OSError:
            pass
        return {"path": str(output), **fractions}
    except Exception:
        return {}


def _office_document_text(config: dict, window_id: int | None, title: str = "") -> str:
    """Read the saved Office file when clipboard select-all is unreliable."""
    info = _focused_window_info(config)
    name = str(title or info.get("title") or "").strip()
    name = re.sub(r"\s+-\s+WPS Office\s*$", "", name, flags=re.I).lstrip("*").strip()
    if not name or "/" in name:
        return ""
    candidates = [Path.home() / "下载", Path.home() / "Documents",
                  Path.home() / "Desktop", Path.home() / "Downloads"]
    for directory in candidates:
        path = directory / name
        if path.is_file():
            try:
                return _extract_document_text(path, 200000) or ""
            except Exception:
                return ""
    return ""


def _focused_window_info(config: dict) -> dict:
    result = _niri_json(["focused-window"], config)
    if not result.get("ok"):
        return {}
    try:
        window = json.loads(result.get("output") or "{}")
        if not isinstance(window, dict):
            return {}
        return {"id": int(window.get("id") or 0),
                "app_id": str(window.get("app_id") or window.get("appId") or ""),
                "app_name": str(window.get("app_name") or window.get("appName") or ""),
                "pid": int(window.get("pid") or 0),
                "title": str(window.get("title") or "")}
    except (ValueError, TypeError):
        return {}




def _document_track(config: dict, *, reset: bool = False) -> dict:
    """Estimate the vertical document scroll between two screen captures."""
    try:
        from PIL import Image
        import numpy as np
    except Exception as error:
        return {"ok": False, "error": f"缺少图像依赖：{error}"}
    geometry = _focused_output_geometry(config)
    if not geometry.get("width") or not geometry.get("height"):
        return {"ok": False, "error": "无法确定当前屏幕"}
    capture_geometry = f"{int(geometry['width'])}x{int(geometry['height'])}+{int(geometry.get('x') or 0)}+{int(geometry.get('y') or 0)}"
    capture = _screen_capture().capture(capture_geometry, label="track")
    if not capture.get("ok"):
        return {"ok": False, "error": str(capture.get("error") or "截图失败")}
    path = str(capture["path"])
    try:
        image = Image.open(path).convert("RGB")
    except Exception as error:
        return {"ok": False, "error": f"图像读取失败：{error}"}
    width, height = image.size
    with _TRACK_LOCK:
        known_roi = None if reset else _TRACK_STATE.get("roi")
    if known_roi:
        roi = tuple(int(value) for value in known_roi)
        if len(roi) != 4 or roi[2] <= 0 or roi[3] <= 0:
            known_roi = None
    if not known_roi:
        page = _crop_document_page(path, save=False)
        if page:
            roi = (int(page["x"]), int(page["y"]), int(page["width"]), int(page["height"]))
        else:
            roi = (0, 0, width, height)
    # The annotation toolbar and panel are deliberately excluded from the
    # tracking profile.  Yellow highlight pixels are masked as well.
    x0, y0, rw, rh = roi
    y0 = y0 + int(rh * 0.04)
    rh = max(40, int(rh * 0.72))
    x0 = x0 + int(rw * 0.08)
    rw = max(80, int(rw * 0.84))
    try:
        crop = np.asarray(image.crop((x0, y0, x0 + rw, y0 + rh)))
        bright = (crop[:, :, 0] > 180) & (crop[:, :, 1] > 150) & (crop[:, :, 2] < 150)
        gray = (crop[:, :, 0].astype(np.int32) * 299
                + crop[:, :, 1].astype(np.int32) * 587
                + crop[:, :, 2].astype(np.int32) * 114) // 1000
        dark = (gray < 165) & ~bright
        profile = dark[:, int(rw * 0.06):int(rw * 0.94)].sum(axis=1).astype(np.float64)
        kernel = max(3, rh // 120)
        profile = np.convolve(profile, np.ones(kernel) / kernel, mode="same")
    except Exception as error:
        return {"ok": False, "error": f"跟踪画面处理失败：{error}"}
    with _TRACK_LOCK:
        previous = _TRACK_STATE.get("profile")
        same_screen = _TRACK_STATE.get("screen") == str(geometry.get("name") or "")
        if reset or previous is None or not same_screen or len(previous) != len(profile):
            _TRACK_STATE.update({
                "screen": str(geometry.get("name") or ""), "profile": profile,
                "image_width": width, "image_height": height,
                "logical_width": int(geometry.get("width") or 0),
                "logical_height": int(geometry.get("height") or 0), "roi": roi,
            })
            return {"ok": True, "dy": 0.0, "confidence": 1.0, "reset": True}
        height_count = len(profile)
        max_shift = min(760, height_count // 2)
        a = previous - previous.mean()
        b = profile - profile.mean()
        best_shift = 0
        best_corr = -1.0
        for shift in range(-max_shift, max_shift + 1):
            if shift >= 0:
                left = a[shift:]
                right = b[:height_count - shift]
            else:
                left = a[:height_count + shift]
                right = b[-shift:]
            if len(left) < 30:
                continue
            denominator = float(np.sqrt((left * left).sum() * (right * right).sum()))
            if denominator <= 1e-6:
                continue
            corr = float((left * right).sum() / denominator)
            if corr > best_corr:
                best_corr = corr
                best_shift = shift
        _TRACK_STATE["profile"] = profile
        _TRACK_STATE["roi"] = roi
    image_scale = (width / max(1, int(geometry.get("width") or width)))
    # Positive correlation shift means the document moved up on screen
    # (wheel-down), so the overlay must move up with it.
    dy = -best_shift / max(1.0, image_scale)
    if best_corr < 0.30:
        return {"ok": True, "dy": 0.0, "confidence": round(max(0.0, best_corr), 3),
                "shift": best_shift}
    return {"ok": True, "dy": round(dy, 1), "confidence": round(best_corr, 3),
            "shift": best_shift}


def _track_text_key(value: str) -> str:
    text = str(value or "").lower()
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[^0-9a-z\u3400-\u9fff]+", "", text)
    return text


def _document_relocate(config: dict) -> dict:
    """Re-locate existing highlighted quotes on the current page via OCR.

    This is the fast path used after a scroll.  It avoids another model call;
    if the user moved to a page without the old quotes, the shell asks for a
    fresh annotation instead.
    """
    with _ANNOTATION_LOCK:
        current = dict(_ANNOTATION_STATE)
    highlights = [dict(item) for item in (current.get("highlights") or []) if isinstance(item, dict)]
    if not highlights:
        return {"ok": False, "error": "没有可跟踪的圈注"}
    geometry = _focused_output_geometry(config)
    if not geometry.get("width") or not geometry.get("height"):
        return {"ok": False, "error": "无法确定当前屏幕"}
    capture_geometry = f"{int(geometry['width'])}x{int(geometry['height'])}+{int(geometry.get('x') or 0)}+{int(geometry.get('y') or 0)}"
    capture = _screen_capture().capture(capture_geometry, label="relocate")
    if not capture.get("ok"):
        return {"ok": False, "error": str(capture.get("error") or "截图失败")}
    page = _crop_document_page(str(capture["path"]), save=False)
    try:
        raw, pages = _deepseek_ocr(config, Path(capture["path"]), "rich_layout_recognition")
    except Exception as error:
        return {"ok": False, "error": f"OCR 失败：{error}"}
    blocks = parse_blocks(raw)
    if not blocks and isinstance(pages, (list, tuple)):
        blocks = parse_blocks("\n".join(str(page_item) for page_item in pages))
    if not blocks:
        return {"ok": False, "error": "当前页面没有可识别文字"}
    width = int(geometry.get("width") or 0)
    height = int(geometry.get("height") or 0)
    origin_x = int(geometry.get("x") or 0)
    origin_y = int(geometry.get("y") or 0)
    fx, fy, fw, fh = 0.0, 0.0, 1.0, 1.0
    if page:
        fx, fy, fw, fh = (float(page.get("fx", 0)), float(page.get("fy", 0)),
                          float(page.get("fw", 1)), float(page.get("fh", 1)))
    mapped = []
    for item in highlights:
        wanted = _track_text_key(str(item.get("text") or ""))
        if len(wanted) < 2:
            continue
        best = None
        best_score = 0.0
        for block in blocks:
            candidate = _track_text_key(str(block.get("text") or ""))
            if not candidate:
                continue
            if candidate == wanted:
                score = 1.0
            elif wanted in candidate or candidate in wanted:
                score = min(len(wanted), len(candidate)) / max(len(wanted), len(candidate))
            else:
                # Check a stable prefix/suffix for OCR splitting differences.
                prefix = 0
                for left, right in zip(wanted, candidate):
                    if left != right:
                        break
                    prefix += 1
                score = prefix / max(len(wanted), 1) if prefix >= 8 else 0.0
            if score > best_score:
                best_score = score
                best = block
        if best is None or best_score < 0.45:
            continue
        x = origin_x + (fx + best["x1"] / 1000.0 * fw) * width
        y = origin_y + (fy + best["y1"] / 1000.0 * fh) * height
        w = (best["x2"] - best["x1"]) / 1000.0 * fw * width
        h = (best["y2"] - best["y1"]) / 1000.0 * fh * height
        mapped.append({**item, "x": round(x, 1), "y": round(y, 1),
                       "width": round(w, 1), "height": round(h, 1)})
    if not mapped:
        return {"ok": False, "error": "当前页面没有找到原来的重点位置"}
    with _ANNOTATION_LOCK:
        _ANNOTATION_STATE["highlights"] = mapped
        _ANNOTATION_STATE["screen"] = {"x": origin_x, "y": origin_y, "width": width,
                                       "height": height, "name": str(geometry.get("name") or "")}
    return {"ok": True, "highlights": mapped, "matched": len(mapped),
            "total": len(highlights), "screen": _ANNOTATION_STATE.get("screen", {})}




def _document_annotator() -> DocumentAnnotator:
    return _AGENT_RUNTIME.get('surface.document_annotator')


def _hide_annotations_for_capture() -> None:
    """Let Quickshell remove the overlay before taking a fresh screenshot."""
    with _ANNOTATION_LOCK:
        if not _ANNOTATION_STATE.get("active") and not _ANNOTATION_STATE.get("highlights"):
            return
        _ANNOTATION_STATE.update({"active": False, "summary": "", "highlights": [],
                                  "goal": "", "error": ""})
        _ANNOTATION_STATE["revision"] = int(_ANNOTATION_STATE.get("revision") or 0) + 1
    time.sleep(0.85)


def _publish_annotation(result: dict) -> dict:
    """Store the latest annotation state and stamp the response for QML polling."""
    global _ANNOTATION_STATE
    payload = dict(result)
    try:
        info = _focused_window_info(load_config())
        payload["window_id"] = int(info.get("id") or 0)
        payload["app_id"] = str(info.get("app_id") or "")
        payload["title"] = str(info.get("title") or "")
    except Exception:
        pass
    with _ANNOTATION_LOCK:
        if payload.get("ok"):
            _ANNOTATION_STATE.update(payload)
            _ANNOTATION_STATE["active"] = True
            _ANNOTATION_STATE["error"] = ""
        else:
            _ANNOTATION_STATE.update({"active": False, "summary": "", "highlights": [],
                                      "goal": str(payload.get("goal") or ""),
                                      "error": str(payload.get("error") or "圈注失败")})
        _ANNOTATION_STATE["revision"] = int(_ANNOTATION_STATE.get("revision") or 0) + 1
        payload.update({
            "active": _ANNOTATION_STATE["active"],
            "revision": _ANNOTATION_STATE["revision"],
            "summary": _ANNOTATION_STATE["summary"],
            "highlights": _ANNOTATION_STATE["highlights"],
            "error": _ANNOTATION_STATE["error"],
        })
    return payload




def _image_analyzer() -> ImageAnalysisService:
    return _AGENT_RUNTIME.get('surface.image_analyzer')




def _intent_suggester() -> IntentSuggestionService:
    return _AGENT_RUNTIME.get('surface.intent_suggester')




def _text_analyzer() -> TextAnalysisService:
    return _AGENT_RUNTIME.get('surface.text_analyzer')




def _guide_service() -> GuideService:
    return _AGENT_RUNTIME.get('surface.guide')




def _clipboard_analyzer() -> ClipboardAnalyzer:
    return _AGENT_RUNTIME.get('surface.clipboard_analyzer')




def _nl_search() -> NaturalLanguageSearch:
    return _AGENT_RUNTIME.get('surface.nl_search')




def _caption_service() -> LiveCaptionService:
    return _AGENT_RUNTIME.get('surface.captions')


def request_chat_full(config: dict, message: str, session_id: str,
                      attachments=None, options: dict | None = None,
                      terminal=None, modality=None) -> dict:
    runtime = aif_runtime()
    terminal = terminal or runtime.device.identity.terminal
    if isinstance(terminal, str):
        try:
            terminal = TerminalKind(terminal)
        except ValueError:
            terminal = runtime.device.identity.terminal
    return execution_core().run("command", "chat", {
        "message": message, "session_id": session_id,
        "attachments": list(attachments or []), "terminal": terminal,
        "modality": modality or Modality.KEYBOARD,
        "options": dict(options or {})})


def _build_execution_core() -> ExecutionCore:
    return _bootstrap.build_execution_core_from(
        runtime=aif_runtime, application=application,
        interaction=interaction_runtime,
        record_chat=lambda message: knowledge().ingest(message, source="chat"))


_LEGACY_STATE_FILES = (
    "aif.sqlite3.vectors",
    "proactive/events.sqlite3",
    "proactive/turns.sqlite3",
    "proactive/wal.sqlite3",
    "proactive/memory.sqlite3",
    "proactive/memory.sqlite3.vectors",
)


def _legacy_state_status() -> dict:
    status = {}
    for relative in _LEGACY_STATE_FILES:
        path = STATE_DIR / relative
        if path.is_file():
            try:
                status[relative] = {"bytes": path.stat().st_size}
            except OSError:
                continue
    return status


_HEALTH_CACHE: dict = {"at": 0.0, "value": {}}
_HEALTH_CACHE_LOCK = threading.RLock()
_HEALTH_TTL = 30.0


def _timeout_stats() -> dict:
    try:
        return aif_runtime().registry.timeout_stats()
    except Exception:
        return {"active": 0, "limit": 0, "total": 0}


def _operation_stats() -> dict:
    try:
        return aif_runtime().registry.operations.stats()
    except Exception:
        return {"counts": {}, "total": 0, "uncertain": 0, "pending": 0,
                "recent": []}


def _health_probe_block(keep: int = 24) -> dict:
    """Expensive Linux probes, cached so QML polling stays cheap."""
    now = time.time()
    keep = max(0, int(keep))
    with _HEALTH_CACHE_LOCK:
        cached = dict(_HEALTH_CACHE.get("value") or {})
        if (cached and keep == int(_HEALTH_CACHE.get("keep") or 0)
                and now - float(_HEALTH_CACHE.get("at") or 0) < _HEALTH_TTL):
            return cached
    value = {
        "platform": probe_platform(),
        "artifacts": prune_state_dir(STATE_DIR, keep=keep, apply=False),
        "databases": _AGENT_RUNTIME.databases.status(),
        "legacy_state": _legacy_state_status(),
    }
    with _HEALTH_CACHE_LOCK:
        _HEALTH_CACHE.update({"at": now, "keep": keep, "value": value})
    return value


def _health_payload() -> dict:
    config = load_config()
    computer = _computer_config(config)
    try:
        runtime_status = aif_runtime().status()
    except Exception as error:
        runtime_status = {"error": str(error)}
    vision_cfg = config.get("vision") if isinstance(config.get("vision"), dict) else {}
    memory_cfg = config.get("memory") if isinstance(config.get("memory"), dict) else {}
    artifacts_cfg = config.get("artifacts") if isinstance(config.get("artifacts"), dict) else {}
    probe = _health_probe_block(int(artifacts_cfg.get("keep") or 24))
    return {
        "ok": True,
        "app": APP,
        "version": VERSION,
        "configured": bool(
            str(config.get("api_key") or "").strip()
            or str(config.get("base_url") or "").startswith("http://127.")
        ),
        "model": config.get("model", ""),
        "provider": config.get("provider", ""),
        "computer_control": computer.get("enabled") is not False,
        "security": {
            "require_token": bool(_security_config(config).get("require_token")),
            "token_path": str(_API_AUTH.path),
            "unix_socket": str(_unix_socket_path()),
            "warning": ("" if _security_config(config).get("require_token")
                        else "loopback API is unauthenticated; set security.require_token=true"),
            "sandbox": SandboxManager(config_provider=lambda: config).status(),
        },
        "vision": {
            "enabled": vision_cfg.get("enabled") is True,
            "configured": bool(
                str(vision_cfg.get("base_url") or "").strip()
                and str(vision_cfg.get("model") or "").strip()
            ),
            "provider": str(vision_cfg.get("provider") or ""),
            "model": str(vision_cfg.get("model") or ""),
        },
        "voice": _voice_capabilities(),
        "deepseek": {
            "ready": _deepseek_ready(config),
            "server_tools": (config.get("deepseek") or {}).get("server_tools"),
            "api_style": config.get("api_style", "chat"),
        },
        "aif": {
            "version": aip.AIP_VERSION,
            "device": runtime_status.get("device"),
            "state": runtime_status.get("state"),
            "store": runtime_status.get("store"),
            "memory": {
                "embedding": SemanticEmbedding(
                    base_url=str(memory_cfg.get("embedding_base_url") or ""),
                    model=str(memory_cfg.get("embedding_model") or "")).status(),
                "legacy_vector_file": bool(
                    (runtime_status.get("store") or {}).get("path")
                    and Path(str((runtime_status["store"]).get("path")) + ".vectors").is_file()),
            },
            "platform": probe["platform"],
            "artifacts": probe["artifacts"],
            "databases": probe["databases"],
            "legacy_state": probe["legacy_state"],
            "timeouts": _timeout_stats(),
            "persistence_errors": PERSISTENCE.snapshot(),
            "execution_operations": execution_core().operations(),
            "operations": _operation_stats(),
        },
    }


def _aif_capabilities_payload() -> dict:
    runtime = aif_runtime()
    config = load_config()
    registry = runtime.registry.scoped_tools(
        _tool_specs(config, ""),
        lambda name, arguments, sid: _execute_tool(name, arguments, config, sid),
    )
    return {
        "ok": True,
        "names": registry.names(),
        "specs": registry.specs(),
        "permissions": runtime.registry.policy.check(
            "run_shell", aip.RiskLevel.HIGH
        ).to_dict(),
    }


def _surface_text_analyze(body: dict):
    text = str(body.get("text") or "")
    if not text.strip():
        return 400, {"ok": False, "error": "没有可分析的文本"}
    try:
        return 200, _text_analyzer().analyze(
            text, action=str(body.get("action") or "summarize"),
            target_language=str(body.get("target_language") or "zh"))
    except Exception as error:
        return 502, {"ok": False, "error": str(error)}


def _surface_files_analyze(body: dict):
    paths = body.get("paths") if isinstance(body.get("paths"), list) else []
    if not paths:
        return 400, {"ok": False, "error": "没有选择文件"}
    try:
        return 200, _file_analyzer().analyze(
            [str(item) for item in paths],
            action=str(body.get("action") or "summarize"),
            target_language=str(body.get("target_language") or "zh"))
    except Exception as error:
        return 502, {"ok": False, "error": str(error)}


def _surface_image_analyze(body: dict):
    path = str(body.get("path") or "").strip()
    if not path:
        return 400, {"ok": False, "error": "缺少图片路径"}
    return 200, _image_analyzer().analyze(path, prompt=str(body.get("prompt") or ""))


def _surface_url_analyze(body: dict):
    url = str(body.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return 400, {"ok": False, "error": "只支持 http(s) URL"}
    try:
        _, text, _ = _read_url(url)
        result = _text_analyzer().analyze(
            text, action=str(body.get("action") or "summarize"),
            target_language=str(body.get("target_language") or "zh"))
        result["url"] = url
        return 200, result
    except Exception as error:
        return 502, {"ok": False, "error": str(error)}


def _surface_clipboard_analyze(body: dict):
    text = str(body.get("text") or "")
    if not text:
        return 400, {"ok": False, "error": "剪贴板内容为空"}
    config = load_config()
    cfg = config.get("clipboard") if isinstance(config.get("clipboard"), dict) else {}
    if cfg.get("enabled") is False:
        return 400, {"ok": False, "error": "剪贴板分析已关闭"}
    try:
        return 200, _clipboard_analyzer().analyze(text)
    except Exception as error:
        return 502, {"ok": False, "error": str(error)}


def _surface_nlsearch(body: dict):
    query = str(body.get("query") or body.get("q") or "").strip()
    if not query:
        return 400, {"ok": False, "error": "搜索词不能为空"}
    search_cfg = load_config().get("search") or {}
    if isinstance(search_cfg, dict) and search_cfg.get("enabled") is False:
        return 400, {"ok": False, "error": "自然语言搜索已关闭"}
    try:
        return 200, _nl_search().search(query)
    except Exception as error:
        return 502, {"ok": False, "error": str(error)}


def _surface_translate(body: dict):
    text = str(body.get("text") or "").strip()
    if not text:
        return 400, {"ok": False, "error": "没有可翻译的文本"}
    try:
        return 200, _translation_service().translate_text(
            text, target=str(body.get("target_language") or ""),
            source=str(body.get("source_language") or ""),
            style=str(body.get("style") or "natural"),
            glossary=body.get("glossary") if isinstance(body.get("glossary"), dict) else None)
    except Exception as error:
        return 502, {"ok": False, "error": str(error)}


_AGENT_ROUTE_DEPS = AgentRouteDependencies(
    chat=lambda config, message, session_id, attachments, *, options,
    terminal, modality: request_chat_full(
        config, message, session_id, attachments, options=options,
        terminal=terminal, modality=modality),
    config=load_config,
    execution_run=lambda domain, action, payload: execution_core().run(
        domain, action, payload),
    application=lambda: application(),
    subagents=lambda: aif_runtime().subagents,
    intent_suggester=lambda: _intent_suggester(),
    suggest_actions=lambda context: suggest_actions(context),
    resolve_app=lambda *args: resolve_app(*args),
    installed_apps=lambda: installed_apps(),
    focused_window=lambda config: _focused_window_info(config),
    activity=lambda: activity_recorder(),
)


def _capability_surface_payload(result: dict) -> dict:
    """Unwrap a capability port result into the legacy surface payload."""
    output = result.get("output")
    payload = dict(output) if isinstance(output, dict) else {"output": output}
    if result.get("error") and not payload.get("error"):
        payload["error"] = result["error"]
    if result.get("requires_confirmation"):
        payload["requires_confirmation"] = True
    if result.get("risk"):
        payload["risk"] = result["risk"]
    payload["ok"] = bool(result.get("ok"))
    for key in ("task_id", "task_status", "approval"):
        if result.get(key):
            payload[key] = result[key]
    return payload


def _surface_app_task(body: dict):
    goal = str(body.get("goal") or "").strip()
    if not goal:
        return 400, {"ok": False, "error": "缺少应用操作目标"}
    try:
        max_steps = int(body.get("max_steps") or 8)
    except (TypeError, ValueError):
        max_steps = 8
    result = execution_core().run("command", "capability", {
        "name": "app_task", "arguments": {
            "goal": goal, "backend": str(body.get("backend") or "auto"),
            "max_steps": max_steps, "confirm": body.get("confirm") is True},
        "operation_id": str(body.get("operation_id") or ""),
        "retry_uncertain": body.get("retry_uncertain") is True})
    payload = _capability_surface_payload(result)
    return (200 if result.get("ok") else 400), payload


def _surface_android_semantic(body: dict):
    goal = str(body.get("goal") or "").strip()
    if not goal:
        return 400, {"ok": False, "error": "缺少 Android 操作目标"}
    result = execution_core().run("command", "capability", {
        "name": "android_semantic", "arguments": {
            "goal": goal, "confirm": body.get("confirm") is True},
        "operation_id": str(body.get("operation_id") or ""),
        "retry_uncertain": body.get("retry_uncertain") is True})
    payload = _capability_surface_payload(result)
    return (200 if result.get("ok") else 400), payload


def _surface_open(body: dict):
    raw = str(body.get("path") or "").strip()
    path = Path(raw).expanduser() if raw else None
    try:
        exists = bool(path) and path.is_file()
    except OSError:
        exists = False
    if not exists:
        return 400, {"error": "文件不存在"}
    return run_device_surface(aif_runtime().resources, "open_app",
                              lambda: _spawn_open(load_config(), str(path.resolve())))


def _surface_translate_screen(body: dict):
    capture = None
    path = str(body.get("path") or "").strip()
    if not path:
        try:
            capture = _screen_capture().capture(
                str(body.get("geometry") or ""), screen=str(body.get("screen") or ""),
                label="translate")
        except Exception as error:
            return 500, {"ok": False, "error": str(error)}
        if not capture.get("ok"):
            return 500, capture
        path = capture["path"]
    try:
        result = _translation_service().translate_image(
            path, target=str(body.get("target_language") or ""),
            source=str(body.get("source_language") or ""),
            style=str(body.get("style") or "natural"),
            purpose=str(body.get("purpose") or "text_recognition"))
        result["capture"] = capture or {"ok": True, "path": path}
        result["path"] = path
        return 200, result
    except Exception as error:
        return 502, {"ok": False, "error": str(error)}


def _surface_document_relocate(body: dict):
    config = load_config()
    if _computer_config(config).get("allow_windows", True) is False:
        return 403, {"ok": False, "error": "屏幕跟踪未启用"}
    result = _document_relocate(config)
    return (200 if result.get("ok") else 400), result


def _surface_document_track(body: dict):
    config = load_config()
    if _computer_config(config).get("allow_windows", True) is False:
        return 403, {"ok": False, "error": "屏幕跟踪未启用"}
    result = _document_track(config, reset=body.get("reset") is True)
    return (200 if result.get("ok") else 400), result


def _surface_document_command_plan(body: dict):
    config = load_config()
    if _computer_config(config).get("allow_documents", True) is False:
        return 403, {"ok": False, "error": "文档编辑未启用"}
    try:
        window_id = int(body.get("window_id")) if body.get("window_id") else None
    except (TypeError, ValueError):
        window_id = None
    try:
        context = _office_collaboration().inspect_selection(
            window_id=str(window_id or ""), save_image=False)
    except Exception:
        context = {}
    selection = (context.get("selection") or {}).get("text") or ""
    document = _office_document_text(config, window_id, str(body.get("title") or ""))
    if len(document.strip()) < 40:
        full = _read_focused_app_text(config, window_id, 120000)
        document = str((full.get("output") or {}).get("text") or "") if full.get("ok") else ""
    if not document.strip() and body.get("document"):
        document = str(body.get("document") or "")
    if not document.strip():
        return 400, {"ok": False, "error": "读取不到当前文档内容"}
    info = _focused_window_info(config)
    result = _document_commands().plan(
        str(body.get("instruction") or ""), document=document,
        selection=str(selection or ""), visible=str(body.get("visible") or ""),
        title=str(body.get("title") or info.get("title") or ""))
    result["document_chars"] = len(document)
    result["selection_chars"] = len(selection)
    return (200 if result.get("ok") else 400), result


def _surface_document_command_execute(body: dict):
    config = load_config()
    if _computer_config(config).get("allow_documents", True) is False:
        return 403, {"ok": False, "error": "文档编辑未启用"}
    plan = body.get("plan") if isinstance(body.get("plan"), dict) else body
    try:
        return 200, _office_collaboration().execute_command(
            plan, window_id=str(body.get("window_id") or ""))
    except Exception as error:
        return 400, {"ok": False, "error": str(error)}


def _surface_office_insert(body: dict):
    if not _office_guard():
        return 403, {"ok": False, "error": "Office 协作未启用"}
    text = str(body.get("text") or "")
    if not text:
        return 400, {"ok": False, "error": "没有要插入的文字"}
    if len(text) > 120000:
        return 400, {"ok": False, "error": "插入文字超过 120000 字符"}
    style = body.get("style") if isinstance(body.get("style"), dict) else {}
    try:
        return run_device_surface(
            aif_runtime().resources, "office_insert_text",
            lambda: _office_collaboration().insert_text(
                text, style, window_id=str(body.get("window_id") or "")))
    except Exception as error:
        return 400, {"ok": False, "error": str(error)}


def _surface_app_read(body: dict):
    try:
        window_id = int(body.get("window_id")) if body.get("window_id") else None
    except (TypeError, ValueError):
        window_id = None
    try:
        limit = int(body.get("max_chars") or 24000)
    except (TypeError, ValueError):
        limit = 24000
    result = _read_focused_app_text(load_config(), window_id,
                                    max(1000, min(120000, limit)))
    return (200 if result.get("ok") else 400), result


def _surface_app_analyze(body: dict):
    try:
        window_id = int(body.get("window_id")) if body.get("window_id") else None
    except (TypeError, ValueError):
        window_id = None
    action = str(body.get("action") or "summarize").lower()
    read = _read_focused_app_text(load_config(), window_id, 120000)
    if not read.get("ok"):
        return 400, read
    output = read.get("output") or {}
    text = str(output.get("text") or "")
    if action in ("extract", "read"):
        return 200, {"ok": True, "action": action, "text": text,
                     "chars": output.get("chars", len(text)),
                     "truncated": output.get("truncated", False)}
    try:
        result = _text_analyzer().analyze(
            text, action=action, target_language=str(body.get("target_language") or "zh"))
    except Exception as error:
        return 502, {"ok": False, "error": str(error)}
    result["chars"] = output.get("chars", len(text))
    result["truncated"] = output.get("truncated", False)
    return 200, result


def _android_guide_payload(goal: str, session, directive: dict, observation: dict,
                          history: list | None, *, repeated: bool = False) -> dict:
    return {"ok": True, "goal": goal,
            "instruction": str(directive.get("instruction") or ""),
            "target": str(directive.get("target") or ""),
            "coordinates": list(directive.get("coordinates") or []),
            "action": str(directive.get("action") or "tap"),
            "done": False, "risk": "low", "platform": "android",
            "session_id": session.session_id if session else "",
            "repeated": repeated,
            "screen_text": str(observation.get("ocr_text") or "")[:6000],
            "history": list(history or [])}


def _android_guide_step(goal: str, history: list | None = None,
                        session_id: str = "") -> dict:
    """Return one grounded natural-language control step for Android.

    A step is only advanced after a fresh observation confirms its expected
    effect.  Repeated calls while the screen is unchanged return the same step
    instead of skipping work.
    """
    config = load_config()
    device = android_serial(config)
    if not device:
        return {"ok": False, "error": "没有可用的 Android 设备"}
    store = ControlSessionStore(STATE_DIR / "aif.sqlite3")
    session = store.load(session_id) if session_id else None
    if session is not None and session.status in ("done", "rolled_back"):
        return {"ok": True, "goal": goal, "instruction": "目标已完成",
                "target": "", "done": True, "platform": "android",
                "session_id": session.session_id}
    services = android_operator_services()
    observation = _android_ops._mobile_observe(services, config, device)
    context = _android_ops._android_control_context(
        services, config, device, goal, observation)
    if session is not None:
        current = session.current()
        if current is not None:
            if not _android_ops._android_step_effect(
                    current.directive, context, session.baseline):
                plan = _android_ops._android_refine_plan(
                    _android_ops.RuleControlPlanner(
                        preferences=getattr(services, "preferences", None)).plan(
                            goal, context), observation)
                for candidate in plan.directives:
                    if (candidate.id == current.directive.get("id")
                            or candidate.target == current.directive.get("target")):
                        current.directive = candidate.as_dict()
                        store.save(session)
                        break
                return _android_guide_payload(
                    goal, session, current.directive, observation, history,
                    repeated=True)
            session.advance(ok=True, result={"verified": True})
            store.save(session)
    rule_plan = _android_ops.RuleControlPlanner(
        preferences=getattr(services, "preferences", None)).plan(goal, context)
    plan = rule_plan
    if not plan.directives and getattr(services, "control_planner", None) is not None:
        try:
            plan = services.control_planner.plan(goal, context)
        except Exception:
            plan = rule_plan
    plan = _android_ops._android_refine_plan(plan, observation)
    if not plan.directives:
        text = str(observation.get("ocr_text") or "")
        if session is not None:
            session.status = "done"
            store.save(session)
            return {"ok": True, "goal": goal, "instruction": "目标已完成",
                    "target": "", "done": True, "risk": "low",
                    "platform": "android", "session_id": session.session_id,
                    "screen_text": text[:6000], "history": list(history or [])}
        return {"ok": True, "goal": goal,
                "instruction": "当前界面没有找到可操作控件",
                "target": "", "done": bool(text and goal and
                                           goal.casefold() in text.casefold()),
                "risk": "low", "platform": "android",
                "screen_text": text[:6000], "history": list(history or [])}
    directive = plan.directives[0]
    if session is None:
        session = start_session(goal, context.app, "android",
                                [directive.as_dict()])
    else:
        session.append_pending(directive.as_dict())
    session.baseline = {"app": context.app, "activity": context.activity,
                        "ocr_text": context.ocr_text[:2000]}
    store.save(session)
    return _android_guide_payload(goal, session, directive.as_dict(),
                                  observation, history)


def _android_guide_rollback(session_id: str) -> dict:
    store = ControlSessionStore(STATE_DIR / "aif.sqlite3")
    session = store.load(session_id)
    if session is None:
        return {"ok": False, "error": "找不到控制会话"}
    done = [step for step in session.steps if step.status == "done"]
    config = load_config()
    device = android_serial(config)
    actions = build_compensation(session)
    executed = []
    manual = []
    for action in actions:
        if not action.reversible or action.kind == "manual":
            manual.append(action.as_dict())
            continue
        if action.kind == "delete_text":
            count = min(100, max(1, int(action.arguments.get("count") or 1)))
            for _ in range(count):
                _adb(config, ["shell", "input", "keyevent", "KEYCODE_DEL"])
            executed.append(action.as_dict())
        elif action.kind == "back":
            _adb(config, ["shell", "input", "keyevent", "KEYCODE_BACK"])
            executed.append(action.as_dict())
        elif action.kind == "home":
            _adb(config, ["shell", "am", "start", "-a",
                          "android.intent.action.MAIN", "-c",
                          "android.intent.category.HOME"])
            executed.append(action.as_dict())
    session.rollback()
    store.save(session)
    return {"ok": True, "session_id": session.session_id,
            "status": session.status, "undone": len(done),
            "compensations": executed, "manual": manual}

def _surface_guide_execute(body: dict):
    try:
        return 200, _desktop_guide_execute(
            str(body.get("goal") or ""), str(body.get("session_id") or ""))
    except Exception as error:
        return 500, {"ok": False, "error": str(error)}


def _surface_guide_rollback(body: dict):
    try:
        return 200, _android_guide_rollback(str(body.get("session_id") or ""))
    except Exception as error:
        return 500, {"ok": False, "error": str(error)}


def _desktop_guide_step(goal: str, history: list | None = None,
                        session_id: str = "", geometry: str = "",
                        screen: str = "") -> dict:
    store = ControlSessionStore(STATE_DIR / "aif.sqlite3")
    session = store.load(session_id) if session_id else None
    if session is not None and session.status in ("done", "rolled_back"):
        return {"ok": True, "goal": goal, "instruction": "目标已完成",
                "target": "", "done": True, "platform": "desktop",
                "session_id": session.session_id}
    service = _guide_service()
    observation = service.observe(geometry, screen)
    if not observation.get("ok"):
        return observation
    if session is not None:
        current = session.current()
        baseline = str((session.baseline or {}).get("screen_text") or "")
        if (current is not None and baseline
                and not screen_changed(baseline, observation.get("screen_text") or "",
                                       str(current.directive.get("target") or ""))):
            return {"ok": True, "goal": goal,
                    "instruction": str(current.directive.get("instruction") or ""),
                    "target": str(current.directive.get("target") or ""),
                    "done": False, "risk": str(current.directive.get("risk") or "low"),
                    "platform": "desktop", "session_id": session.session_id,
                    "repeated": True, "screen_text": str(
                        observation.get("screen_text") or "")[:12000],
                    "image_path": str(observation.get("path") or "")}
        if current is not None:
            session.advance(ok=True, result={"screen_changed": True})
            store.save(session)
    guide_history = list(history or [])
    if session is not None:
        guide_history = [str(step.directive.get("instruction") or "")
                         for step in session.steps if step.status == "done"]
    result = service.step(goal, history=guide_history, observation=observation)
    if not result.get("ok"):
        return result
    directive = {"instruction": str(result.get("instruction") or ""),
                 "target": str(result.get("target") or ""),
                 "action": "tap", "risk": str(result.get("risk") or "low")}
    if result.get("done") is True:
        if session is not None:
            session.status = "done"
            store.save(session)
        result.update({"platform": "desktop",
                       "session_id": session.session_id if session else ""})
        return result
    if session is None:
        session = start_session(goal, "", "desktop", [directive])
    else:
        session.append_pending(directive)
    session.baseline = {"screen_text": str(
        observation.get("screen_text") or "")[:2000]}
    store.save(session)
    result.update({"platform": "desktop", "session_id": session.session_id,
                   "repeated": False})
    return result


def _desktop_guide_execute(goal: str, session_id: str = "") -> dict:
    step = _desktop_guide_step(goal, session_id=session_id)
    if not step.get("ok") or step.get("done"):
        return step
    instruction = str(step.get("instruction") or "")
    target = str(step.get("target") or "")
    if _APP_RISK_WORDS.search(instruction + " " + target):
        return {**step, "ok": False, "status": "approval",
                "requires_confirmation": True,
                "error": "该桌面操作涉及发送/删除/支付等风险，需要确认"}
    config = load_config()
    observation = _desktop_observe(config)
    shortcut = key_shortcut(instruction)
    if shortcut is not None:
        key, modifiers = shortcut
        result = _send_key(config, key, modifiers)
        action = {"action": "key", "key": key, "modifiers": list(modifiers)}
    else:
        text = type_text(instruction)
        if text and not target:
            result = _desktop_type_text(config, text)
            action = {"action": "type", "text": text}
        else:
            located = locate_a11y(observation.get("a11y_nodes") or [], target)
            if located is None:
                located = locate_block(
                    observation.get("blocks") or [], target,
                    prepared_size=observation.get("prepared_size") or (0, 0),
                    capture_size=observation.get("capture_size") or (0, 0),
                    geometry=observation.get("geometry") or {})
            if located is None:
                return {**step, "ok": False, "status": "clarification",
                        "error": "桌面上没有定位到目标控件",
                        "candidates": [str(item.get("text") or "")
                                       for item in (observation.get("blocks") or [])[:8]]}
            result = _desktop_click(config, located.x, located.y)
            action = {"action": "click", "text": located.text,
                      "x": located.x, "y": located.y}
            if text:
                time.sleep(0.2)
                typed = _desktop_type_text(config, text)
                action["typed"] = text
                result = typed if typed.get("ok") else result
    time.sleep(0.6)
    after = _desktop_observe(config)
    changed = screen_changed(str(observation.get("ocr_text") or ""),
                             str(after.get("ocr_text") or ""), target)
    return {**step, "ok": bool(result.get("ok")) and changed,
            "status": "executed" if result.get("ok") and changed else "unverified",
            "executed": action, "verified": changed,
            "observation_after": str(after.get("ocr_text") or "")[:600],
            "screenshot": after.get("screenshot", "")}


def _surface_guide_step(body: dict):
    cfg = load_config().get("guide") or {}
    if isinstance(cfg, dict) and cfg.get("enabled") is False:
        return 400, {"ok": False, "error": "导航模式已关闭"}
    try:
        if str(body.get("platform") or "desktop").lower() == "android":
            return 200, _android_guide_step(
                str(body.get("goal") or ""),
                body.get("history") if isinstance(body.get("history"), list) else [],
                str(body.get("session_id") or ""))
        return 200, _desktop_guide_step(
            str(body.get("goal") or ""),
            history=body.get("history") if isinstance(body.get("history"), list) else [],
            session_id=str(body.get("session_id") or ""),
            geometry=str(body.get("geometry") or ""),
            screen=str(body.get("screen") or ""))
    except Exception as error:
        return 502, {"ok": False, "error": str(error)}


def _surface_screen_capture(body: dict):
    try:
        result = _screen_capture().capture(
            str(body.get("geometry") or ""), screen=str(body.get("screen") or ""),
            label=str(body.get("label") or "capture"))
        return (200 if result.get("ok") else 500), result
    except Exception as error:
        return 500, {"ok": False, "error": str(error)}


def _office_guard():
    return not _computer_config(load_config()).get("allow_documents", True) is False


def _surface_office_context(body: dict):
    if not _office_guard():
        return 403, {"ok": False, "error": "Office 协作未启用"}
    try:
        return run_device_surface(
            aif_runtime().resources, "office_get_context",
            lambda: _office_collaboration().inspect_selection(
                window_id=str(body.get("window_id") or ""), save_image=False))
    except Exception as error:
        return 400, {"ok": False, "error": str(error)}


def _surface_office_undo(body: dict):
    if not _office_guard():
        return 403, {"ok": False, "error": "文档编辑未启用"}
    try:
        return run_device_surface(
            aif_runtime().resources, "office_undo",
            lambda: _office_collaboration().undo(window_id=str(body.get("window_id") or "")))
    except Exception as error:
        return 400, {"ok": False, "error": str(error)}


def _surface_office_read(body: dict):
    if not _office_guard():
        return 403, {"ok": False, "error": "Office 协作未启用"}
    try:
        limit = int(body.get("max_chars") or 24000)
    except (TypeError, ValueError):
        limit = 24000
    mode = str(body.get("mode") or "visible").lower()
    try:
        window_id = int(body.get("window_id")) if body.get("window_id") else None
    except (TypeError, ValueError):
        window_id = None
    if mode == "full":
        result = _read_focused_app_text(load_config(), window_id,
                                        max(1000, min(120000, limit)))
        if result.get("ok"):
            output = result.get("output") or {}
            text = str(output.get("text") or "")
            result = {"ok": True, "text": text,
                      "chars": output.get("chars", len(text)), "source": "full"}
        return (200 if result.get("ok") else 400), result
    result = _read_focused_app_text(load_config(), window_id,
                                    max(1000, min(120000, limit)))
    return (200 if result.get("ok") else 400), result


def _annotations_state() -> dict:
    with _ANNOTATION_LOCK:
        return dict(_ANNOTATION_STATE)


def _annotations_clear() -> dict:
    with _ANNOTATION_LOCK:
        _ANNOTATION_STATE.update({"active": False, "summary": "", "highlights": [],
                                  "goal": "", "error": ""})
        _ANNOTATION_STATE["revision"] = int(_ANNOTATION_STATE.get("revision") or 0) + 1
        return {"ok": True, "state": dict(_ANNOTATION_STATE)}


def _office_status_payload():
    config = load_config()
    if _computer_config(config).get("allow_documents", True) is False:
        return 403, {"ok": False, "error": "Office 协作未启用"}
    try:
        return 200, _office_collaboration().status()
    except Exception as error:
        return 500, {"ok": False, "error": str(error)}


def _document_annotate_payload(body: dict):
    config = load_config()
    if _computer_config(config).get("allow_windows", True) is False:
        return 403, {"ok": False, "error": "文档标注需要窗口/屏幕访问权限"}
    _hide_annotations_for_capture()
    result = _publish_annotation(
        _document_annotator().annotate(str(body.get("goal") or "")))
    return (200 if result.get("ok") else 400), result


def _writing_assist_payload(body: dict):
    try:
        result = _writing_service().assist(
            str(body.get("instruction") or ""),
            mode=str(body.get("mode") or "continue"),
            document=str(body.get("document") or ""),
            selection=str(body.get("selection") or ""),
            title=str(body.get("title") or ""),
            target_language=str(body.get("target_language") or "zh"))
        return (200 if result.get("ok") else 400), result
    except Exception as error:
        return 502, {"ok": False, "error": str(error)}


def _skills_payload() -> dict:
    return {"ok": True, "dir": str(SKILLS_DIR),
            "skills": _discover_skills(load_config())}


def _captions_start_payload(source: str, translate_to: str) -> dict:
    voice = _voice_config(load_config())
    source = source or str(voice.get("captions_source") or "system")
    target = translate_to if translate_to is not None else str(voice.get("captions_translate") or "")
    if target in ("none", "off"):
        target = ""
    return _caption_service().start(source=source, translate_to=target)


def _redacted_preview(value, *, limit: int = 400) -> str:
    secret_keys = ("api_key", "token", "secret", "password", "authorization")
    def scrub(item):
        if isinstance(item, dict):
            return {str(key): ("***" if any(word in str(key).lower()
                                           for word in secret_keys) else scrub(val))
                    for key, val in item.items()}
        if isinstance(item, list):
            return [scrub(entry) for entry in item[:20]]
        return item
    try:
        text = json.dumps(scrub(value), ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(value)
    return text[:limit]


def _approvals_payload() -> list[dict]:
    rows = []
    for task in aif_runtime().list_tasks(limit=100):
        if str(task.get("status") or "") != "waiting_confirmation":
            continue
        meta = task.get("meta") if isinstance(task.get("meta"), dict) else {}
        proof = meta.get("approval")
        if not isinstance(proof, dict):
            continue
        binding = proof.get("binding") if isinstance(proof.get("binding"), dict) else {}
        step_id = str(binding.get("step_id") or "")
        steps = ((task.get("plan") or {}).get("steps") or [])
        step = next((item for item in steps if str(item.get("step_id") or "") == step_id), {})
        view = ApprovalView.from_task(task, step, proof)
        value = view.as_dict()
        value["arguments_preview"] = _redacted_preview(step.get("arguments") or {})
        rows.append(value)
    return rows


def _approval_task(task_id: str, approval_id: str) -> dict | None:
    task = aif_runtime().get_task(task_id)
    if not isinstance(task, dict) or str(task.get("status") or "") != "waiting_confirmation":
        return None
    proof = (task.get("meta") or {}).get("approval")
    if not isinstance(proof, dict) or str(proof.get("id") or "") != approval_id:
        return None
    return task


def _approve_approval(task_id: str, approval_id: str) -> dict:
    if _approval_task(task_id, approval_id) is None:
        return {"ok": False, "error": "审批已过期或与任务不匹配"}
    result = execution_core().run("task", "resume", {
        "task_id": task_id, "confirmed": True,
        "retry_uncertain": False, "approval_id": approval_id})
    return _turn_payload(result)


def _reject_approval(task_id: str, approval_id: str) -> bool:
    if _approval_task(task_id, approval_id) is None:
        return False
    return bool(execution_core().run("task", "cancel", {"task_id": task_id}))


def _tasks_payload(session_id: str) -> list[dict]:
    tasks = aif_runtime().list_tasks(session_id)
    return [{"version": aip.AIP_VERSION,
             "failure_class": classify_failure(task.get("error")),
             **task} for task in tasks]


def _deepseek_capabilities_payload() -> dict:
    provider = aif_runtime().provider()
    root = provider._tool_root()
    return {"ok": True, "provider": provider.name,
            "capabilities": provider.capabilities().to_dict(),
            "endpoints": {
                "chat": provider.chat_endpoint(),
                "responses": provider.responses_endpoint(),
                "messages": provider.messages_endpoint(),
                "search": root + "/v1/tools/search",
                "fetch": root + "/v1/tools/fetch",
                "ocr": root + "/v1/tools/ocr",
                "asr": root + "/v1/tools/asr",
                "tts": root + "/v1/tools/tts",
                "files": root + "/files"}}


def build_api_router(*, stopping: threading.Event | None = None) -> HttpRouter:
    router = HttpRouter()
    register_system_routes(router, SystemRouteDependencies(
        health=lambda: {"ok": True, "app": APP, "version": VERSION},
        diagnostics=_health_payload,
        load_config=load_config,
        patch_config=CONFIG_STORE.patch,
    ))
    register_agent_os_routes(router, AgentOsRouteDependencies(
        service=lambda: aif_runtime().agent_os,
        runtime=aif_runtime,
    ))
    register_aif_routes(router, AifRouteDependencies(
        schema=aip.schema,
        status=lambda: aif_runtime().status(),
        devices=lambda: aif_runtime().list_devices(),
        tasks=_tasks_payload,
        capabilities=_aif_capabilities_payload,
        metrics=lambda: {
            **interaction_runtime().metrics.snapshot(),
            "execution": aif_runtime().execution_state.summary(),
        },
        handle_event=lambda event: _turn_payload(
            execution_core().run("event", "aip", event)),
        resume_task=lambda task_id, retry_uncertain, approval_id: _turn_payload(
            execution_core().run("task", "resume", {
                "task_id": task_id, "confirmed": True,
                "retry_uncertain": retry_uncertain, "approval_id": approval_id})
        ),
        cancel_task=lambda task_id: execution_core().run(
            "task", "cancel", {"task_id": task_id}),
        operations=_operation_stats,
        approvals=_approvals_payload,
        approve=_approve_approval,
        reject=_reject_approval,
        trace=lambda trace_id: aif_runtime().traces.tree(trace_id),
    ))
    router.add("GET", "/v1/aif/logs", lambda request: json_response({
        "ok": True, "records": EVENT_LOGGER.records(
            level=request.query_one("level"),
            category=request.query_one("category"),
            limit=int(request.query_one("limit", "50") or 50))}))
    router.add("GET", "/v1/aif/preferences", lambda request: json_response(
        android_operator_services().preferences.snapshot(
            request.query_one("scope"))))
    router.add("GET", "/v1/aif/control-sessions", lambda request: json_response({
        "ok": True, "sessions": [
            session.as_dict() for session in ControlSessionStore(
                STATE_DIR / "aif.sqlite3").recent(
                    int(request.query_one("limit", "10") or 10))]}))
    router.add("GET", "/v1/aif/ui-state", lambda request: json_response({
        "ok": True, **android_operator_services().ui_tracker.snapshot()}))
    router.add("GET", "/v1/aif/user-model", lambda request: json_response(
        android_operator_services().user_model.snapshot()))
    register_execution_routes(router, ExecutionRouteDependencies(
        runs=lambda task_id, limit: aif_runtime().execution_state.recent(
            task_id=task_id, limit=limit),
        run=lambda run_id: aif_runtime().execution_state.get(run_id),
        replay=lambda run_id: aif_runtime().replay_run(run_id),
        fork=lambda run_id, task_id, persist: aif_runtime().fork_run(
            run_id, task_id=task_id, persist=persist),
    ))
    register_aif_management_routes(router, AifManagementDependencies(
        runtime=aif_runtime,
        artifacts=_artifact_store,
    ))
    register_tool_permission_routes(router, ToolPermissionDependencies(
        store=lambda: aif_runtime().tool_permissions,
    ))

    def _cognitive_feedback(request):
        body = request.json()
        return json_response(aif_runtime().cognitive.observe_feedback(
            str(body.get("action") or "act"),
            accepted=body.get("accepted") is True,
            components=dict(body.get("components") or {}),
            context=str(body.get("context") or ""),
            deep_vector=body.get("features")))
    router.add("POST", "/v1/cognitive/feedback", _cognitive_feedback)

    def _rl_transition(request):
        from aif.cognitive.offline_rl import Transition
        body = request.json()
        runtime = aif_runtime()
        if runtime.offline_rl is None:
            return json_response({"ok": False, "error": "RL policy unavailable"})
        runtime.offline_rl.add_transition(Transition(
            tuple(float(value) for value in body.get("state") or ()),
            str(body.get("action") or "act"),
            float(body.get("reward") or 0),
            tuple(float(value) for value in body.get("next_state") or ()),
            body.get("done") is True))
        return json_response({"ok": True,
                              "buffer": len(runtime.offline_rl.buffer.items)})
    router.add("POST", "/v1/cognitive/rl/transition", _rl_transition)
    router.add("POST", "/v1/cognitive/rl/train", lambda request: json_response({
        "ok": True, **aif_runtime().offline_rl.train(
            epochs=int(request.json().get("epochs") or 1),
            batch_size=int(request.json().get("batch_size") or 32))}))
    router.add("GET", "/v1/cognitive/rl/state", lambda request: json_response({
        "ok": True, **aif_runtime().offline_rl.snapshot(),
        "buffer": len(aif_runtime().offline_rl.buffer.items),
        "q": aif_runtime().offline_rl.q_values([0.0] * 8)}))
    router.add("GET", "/v1/aif/cognition", lambda request: json_response({
        "ok": True, **aif_runtime().cognitive.context(
            request.query_one("session_id"))}))
    def _proactive_feedback(request):
        body = request.json()
        model = android_operator_services().user_model
        model.observe_feedback("proactive", bool(body.get("accepted")))
        return json_response({"ok": True,
                              "acceptance_rate": model.acceptance_rate("proactive")})
    router.add("POST", "/v1/proactive/feedback", _proactive_feedback)
    router.add("POST", "/v1/aif/memory/sync", lambda request: json_response({
        "ok": True, **(_MEMORY_SYNC.sync_once() if _MEMORY_SYNC is not None
                      else MemorySync(STATE_DIR / "aif.sqlite3",
                                      peers=()).sync_once())}))
    def _memory_write(request):
        body = request.json()
        return json_response(aif_runtime().unified_memory.remember(
            str(body.get("namespace") or "knowledge"),
            str(body.get("kind") or "fact"),
            str(body.get("key") or ""),
            str(body.get("value") or ""),
            source=str(body.get("source") or "api"),
            confidence=float(body.get("confidence") or 0.7),
            ttl_days=(float(body["ttl_days"]) if body.get("ttl_days") is not None
                      else None),
            overwrite=body.get("overwrite") is True))
    router.add("POST", "/v1/aif/memory/write", _memory_write)
    router.add("POST", "/v1/aif/memory/expire", lambda request: json_response({
        "ok": True, "removed": aif_runtime().unified_memory.expire(
            default_ttl_days=float(request.json().get("ttl_days") or 0))}))
    router.add("GET", "/v1/aif/memory/export", lambda request: json_response({
        "ok": True, "records": MemoryHub(STATE_DIR / "aif.sqlite3").export_records(
            namespaces=tuple(filter(None, request.query_one("namespaces").split(","))),
            limit=int(request.query_one("limit", "10000") or 10000))}))
    router.add("POST", "/v1/aif/memory/import", lambda request: json_response({
        "ok": True, **MemoryHub(STATE_DIR / "aif.sqlite3").import_records(
            request.json().get("records") or [],
            overwrite=request.json().get("overwrite") is True)}))
    router.add("GET", "/v1/aif/skills", lambda request: json_response({
        "ok": True, "skills": [skill.as_dict() for skill in
                               android_operator_services().skills.list(
                                   int(request.query_one("limit", "20") or 20))]}))
    register_interaction_routes(router, InteractionRouteDependencies(
        snapshot=lambda: interaction_runtime().snapshot(),
        replay=lambda turn_id: interaction_runtime().replay(turn_id),
        metrics=lambda: {
            **interaction_runtime().metrics.snapshot(),
            "execution": aif_runtime().execution_state.summary(),
        },
        agents=lambda: {
            "ok": True, "plugins": application().plugin_status,
            "loaded": sorted(application().plugin_loader.loaded),
            "orchestration": application().orchestrator.plan(
                resolve_app(_focused_window_info(load_config()), installed_apps()), "当前应用")},
        reload_agents=lambda: application().reload_agents(),
        handle_event=lambda event: execution_core().run(
            "event", "interaction", event),
        resume=lambda: execution_core().run(
            "task", "interaction_resume", {}),
        memory_recall=lambda query, tier, limit: application().memory_recall(
            query, tier=tier, limit=limit),
        verified_state=lambda task_id: verified_ledger().snapshot(task_id),
    ))
    register_voice_routes(router, VoiceRouteDependencies(
        voice_state=lambda: dict(_VOICE_STATE),
        voice_capabilities=_voice_capabilities,
        wake_state=lambda: dict(_WAKE_STATE),
        listen=lambda: _voice_listen(load_config()),
        stop=lambda: _voice_stop(),
        tts=lambda text: _tts_speak(load_config(), text),
        speak=lambda text, verify: voice_runtime().speak_and_play(
            load_config(), text, verify=verify),
        playback_feedback=lambda playback_id, audible, notes:
            voice_runtime().confirm_playback(playback_id, audible, notes),
        playback_state=lambda: voice_runtime().playback_state(),
        stop_playback=lambda: voice_runtime().stop_playback(),
        phrase=lambda app, actions, context: application().voice_phrase(
            app, actions, context=context),
        wake_start=lambda: _wake_start(load_config()),
        wake_stop=_wake_stop,
        wake_ack=_wake_ack))
    register_mcp_routes(router, McpRouteDependencies(
        status=lambda: _mcp_status(load_config()),
        tools=_mcp_tools_payload,
        call=lambda name, args: _mcp_call_tool(load_config(), name, args),
        set_server=lambda name, cfg: _apply_mcp_set(name, cfg)))
    register_stream_routes(router, StreamRouteDependencies(
        snapshot=lambda: interaction_runtime().snapshot(),
        events_after=lambda cursor: interaction_runtime().events_after(cursor),
        cursor=lambda: interaction_runtime().event_cursor(),
        version=aip.AIP_VERSION,
        replay=lambda cursor: interaction_runtime().replay_events(cursor),
        stopping=stopping))
    register_surface_routes(router, SurfaceRouteDependencies({
        "POST /v1/text/analyze": _surface_text_analyze,
        "POST /v1/files/analyze": _surface_files_analyze,
        "POST /v1/image/analyze": _surface_image_analyze,
        "POST /v1/url/analyze": _surface_url_analyze,
        "POST /v1/clipboard/analyze": _surface_clipboard_analyze,
        "POST /v1/nlsearch": _surface_nlsearch,
        "POST /v1/translate": _surface_translate,
        "POST /v1/app/read": _surface_app_read,
        "POST /v1/app/analyze": _surface_app_analyze,
        "POST /v1/guide/step": _surface_guide_step,
        "POST /v1/guide/execute": _surface_guide_execute,
        "POST /v1/guide/rollback": _surface_guide_rollback,
        "POST /v1/screen/capture": _surface_screen_capture,
        "POST /v1/office/context": _surface_office_context,
        "POST /v1/office/undo": _surface_office_undo,
        "POST /v1/office/read": _surface_office_read,
        "POST /v1/office/insert": _surface_office_insert,
        "POST /v1/app/task": _surface_app_task,
        "POST /v1/android/semantic": _surface_android_semantic,
        "POST /v1/open": _surface_open,
        "POST /v1/translate/screen": _surface_translate_screen,
        "POST /v1/document/relocate": _surface_document_relocate,
        "POST /v1/document/track": _surface_document_track,
        "POST /v1/document/command/plan": _surface_document_command_plan,
        "POST /v1/document/command/execute": _surface_document_command_execute,
        **_agent_route_table(_AGENT_ROUTE_DEPS),
    }))
    register_document_routes(router, DocumentRouteDependencies(
        annotations_state=_annotations_state,
        annotations_clear=_annotations_clear,
        office_status=_office_status_payload,
        annotate=_document_annotate_payload,
        writing_assist=_writing_assist_payload))
    register_misc_routes(router, MiscRouteDependencies(
        skills=_skills_payload,
        skill_create=lambda name, desc, content: _skill_create(name, desc, content),
        skill_set=_skill_set_enabled,
        captions_state=lambda: _caption_service().state(),
        captions_start=_captions_start_payload,
        captions_stop=lambda: _caption_service().stop(),
        captions_clear=lambda: _caption_service().clear(),
        knowledge_profile=lambda: knowledge().profile(),
        knowledge_search=lambda q: knowledge().search(q),
        knowledge_remember=lambda value, domain, source, confidence: knowledge().remember(
            value, domain=domain, source=source, confidence=confidence),
        knowledge_feedback=lambda rid, action, domain, value: knowledge().feedback(
            rid, action, domain=domain, value=value)))
    register_deepseek_routes(router, DeepSeekRouteDependencies(
        capabilities=_deepseek_capabilities_payload,
        list_files=lambda purpose: aif_runtime().list_files(purpose=purpose),
        delete_file=lambda file_id: aif_runtime().delete_file(file_id),
        search=lambda q, count, content, question: aif_runtime().search(
            q, count=count, need_content=content, ori_question=question),
        fetch=lambda url: aif_runtime().fetch(url),
        ocr=lambda path, purpose: aif_runtime().ocr(path, purpose),
        asr=lambda path: aif_runtime().asr(path),
        tts=lambda text, voice_id: aif_runtime().tts(text, voice_id),
        upload_file=lambda path, purpose: aif_runtime().upload_file(path, purpose)))
    register_transfer_routes(router, TransferRouteDependencies(
        devices=lambda: _transfer_manager().list_devices(),
        jobs=lambda limit: _transfer_manager().list_jobs(limit=limit),
        get_job=lambda job_id: _transfer_manager().get(job_id),
        send=lambda path, device, remote_dir: _transfer_manager().send(
            path, device=device, remote_dir=remote_dir),
        pull=lambda remote, device, local_dir: _transfer_manager().pull(
            remote, device=device, local_dir=local_dir),
        receive=lambda ip, port: _transfer_manager().receive_mishare(
            phone_ip=ip, port=port),
        cancel=lambda job_id: _transfer_manager().cancel(job_id)))
    return router


EVENT_LOGGER = EventLogger()


Handler = make_http_handler(HttpHandlerDependencies(
    auth=_API_AUTH,
    event_logger=EVENT_LOGGER,
    api_version=aip.AIP_VERSION,
    max_body=MAX_BODY,
    trusted_origin=is_trusted_origin,
    peer_uid=peer_uid,
))

def _migrate_config(config: dict) -> bool:
    """One-time migration for provider/model names retired by DeepSeek."""
    migrated, changed = migrate_config(config)
    if changed:
        config.clear()
        config.update(migrated)
        save_config(migrated)
    return changed


def _stop_daemon_workers() -> bool:
    """Stop producers before draining the work they can submit."""
    def stop_voice():
        voice = _AGENT_RUNTIME.peek("voice")
        if voice is not None:
            return voice.stop_and_wait()

    def stop_captions():
        surface = _AGENT_RUNTIME.peek("surface.captions")
        if surface is not None:
            surface.stop()
            return surface.wait(timeout=3)

    def stop_activity():
        recorder = _AGENT_RUNTIME.peek("activity")
        if recorder is not None:
            return recorder.stop()

    def stop_transfer():
        manager = _AGENT_RUNTIME.peek("surface.transfer")
        if manager is not None:
            return manager.close()

    def stop_workers():
        application_instance = _AGENT_RUNTIME.peek("application")
        loop = getattr(application_instance, "loop", None) if application_instance else None
        aif_instance = _AGENT_RUNTIME.peek("aif")
        loop_stopped = loop is None or loop.stop(timeout=3)
        pool_stopped = (aif_instance is None
                        or aif_instance.registry.shutdown_workers(timeout=2)["active"] == 0)
        return loop_stopped and pool_stopped

    lifecycle = Lifecycle()
    lifecycle.add("workers", stop_workers)
    lifecycle.add("transfer", stop_transfer)
    lifecycle.add("activity", stop_activity)
    lifecycle.add("captions", stop_captions)
    lifecycle.add("voice", stop_voice)
    return all(item["ok"] for item in lifecycle.close())


def _finish_daemon_shutdown(servers: DaemonServers) -> bool:
    requests_drained = servers.close()
    workers_drained = _stop_daemon_workers()
    if not (requests_drained and workers_drained):
        return False
    mcp = _AGENT_RUNTIME.peek("mcp")
    if mcp is not None and not mcp.close():
        return False
    _AGENT_RUNTIME.close()
    return True




def _stop_signal(_signum, _frame) -> None:
    """Turn service-manager termination into the normal cleanup path."""
    raise KeyboardInterrupt


_VOICE_STATE = voice_runtime().voice_state
_VOICE_LOCK = voice_runtime().voice_lock
_WAKE_STATE = voice_runtime().wake_state


# Composition root: module accessors now delegate to one AgentRuntime.
_AGENT_RUNTIME = AgentRuntime()
_bootstrap.register_services(
    _AGENT_RUNTIME,
    {
        "activity": _build_activity_recorder,
        "knowledge": _build_knowledge,
        "ledger": _build_verified_ledger,
        "plugins": _build_plugin_loader,
        "mcp": mcp_runtime,
        "voice": voice_runtime,
        "application": _build_application,
        "interaction": _build_interaction_runtime,
        "aif": _build_aif_runtime,
        "execution": _build_execution_core,
    },
    _bootstrap.surface_factories(lambda: surface_services()),
)


def activity_recorder():
    return _AGENT_RUNTIME.get("activity")


def knowledge():
    return _AGENT_RUNTIME.get("knowledge")


def verified_ledger():
    return _AGENT_RUNTIME.get("ledger")


def application():
    return _AGENT_RUNTIME.get("application")


def interaction_runtime():
    return _AGENT_RUNTIME.get("interaction")


def aif_runtime():
    return _AGENT_RUNTIME.get("aif")


def execution_core():
    return _AGENT_RUNTIME.get("execution")


def _migrate_state_databases() -> list[dict]:
    """Apply table-level migrations for terminal-owned databases."""
    try:
        return run_state_migrations(STATE_DIR)
    except Exception as error:
        print(f"[clavis-agent] schema migration failed: {error}", flush=True)
        return []


_MEMORY_SYNC = None


def main() -> int:
    global _MEMORY_SYNC
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    _API_AUTH.token()
    config = load_config()
    set_redaction_level(_security_config(config).get("redaction"))
    artifacts_cfg = config.get("artifacts") if isinstance(config.get("artifacts"), dict) else {}
    retention = prune_state_dir(
        STATE_DIR,
        keep=int(artifacts_cfg.get("keep") or 24),
        apply=bool(artifacts_cfg.get("prune_on_start", False)))
    print(f"[clavis-agent] artifacts: {retention['scanned']} files, "
          f"{retention['candidates']} over limit"
          + (f", removed {retention['removed']}" if retention["removed"] else ""),
          flush=True)
    logs = trim_logs(STATE_DIR / "mcp",
                     apply=bool(artifacts_cfg.get("trim_logs", False)))
    print(f"[clavis-agent] logs: {logs['scanned']} files, "
          f"{logs['trimmed']} over limit"
          + (f", freed {logs['freed_bytes']} bytes" if logs["freed_bytes"] else ""),
          flush=True)
    _migrate_config(config)
    migrations = _migrate_state_databases()
    if migrations:
        print(f"[clavis-agent] schema migrations: {len(migrations)} components", flush=True)
    try:
        raw_config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw_config = {}
    if not CONFIG_PATH.exists() or "aif" not in raw_config or "deepseek" not in raw_config:
        save_config(config)
    try:
        runtime = aif_runtime()
        print(f"[clavis-agent] AIF {aip.AIP_VERSION} ready: "
              f"{runtime.device.identity.terminal.value}/{runtime.device.identity.device_id} "
              f"store={runtime.store.path}", flush=True)
        operations_cfg = (config.get("operations")
                          if isinstance(config.get("operations"), dict) else {})
        pruned = runtime.registry.operations.prune(
            keep_days=int(operations_cfg.get("keep_days") or 30))
        if pruned:
            print(f"[clavis-agent] operations: pruned {pruned} terminal rows",
                  flush=True)
        reconciled = runtime.registry.operations.reconcile_stale()
        if any(reconciled.values()):
            print(f"[clavis-agent] operations: reconciled "
                  f"{reconciled['running_uncertain']} stale running, "
                  f"{reconciled['claims_released']} claims, "
                  f"{reconciled.get('pending_abandoned', 0)} abandoned pending",
                  flush=True)
        memory_cfg = config.get("memory") if isinstance(config.get("memory"), dict) else {}
        expired = runtime.unified_memory.expire(
            default_ttl_days=float(memory_cfg.get("ttl_days") or 0))
        if expired:
            print(f"[clavis-agent] memory: expired {expired} records", flush=True)
        operation_stats = runtime.registry.operations.stats()
        if (operation_stats["uncertain"] or operation_stats["pending"]
                or operation_stats.get("claimed")):
            print(f"[clavis-agent] operations: "
                  f"{operation_stats['uncertain']} uncertain, "
                  f"{operation_stats['pending']} pending, "
                  f"{operation_stats.get('claimed', 0)} claimed; "
                  "inspect unresolved operations before retrying",
                  flush=True)
        memory_cfg = config.get("memory") if isinstance(config.get("memory"), dict) else {}
        peers = [str(item) for item in (memory_cfg.get("sync_peers") or [])
                 if str(item).strip()]
        if peers:
            _MEMORY_SYNC = MemorySync(
                STATE_DIR / "aif.sqlite3", peers=peers,
                token=str(memory_cfg.get("sync_token") or _API_AUTH.token()),
                interval=float(memory_cfg.get("sync_interval") or 300))
            _MEMORY_SYNC.start()
            print(f"[clavis-agent] memory sync: {len(peers)} peer(s)", flush=True)
    except Exception as error:
        print(f"[clavis-agent] AIF init failed: {error}", flush=True)
    try:
        if (load_config().get("activity") or {}).get("enabled", True) is not False:
            activity_recorder().start()
    except Exception as error:
        print(f"[clavis-agent] activity recorder failed: {error}", flush=True)
    stopping = threading.Event()
    router = build_api_router(stopping=stopping)
    unix_path = _unix_socket_path()
    servers = DaemonServers((HOST, PORT), unix_path, Handler, router=router,
                            stopping=stopping)
    unix_started = servers.start_unix()
    if not unix_started:
        print(f"[clavis-agent] unix socket unavailable: {servers.unix_error}", flush=True)
    signal.signal(signal.SIGTERM, _stop_signal)
    if not _security_config(config).get("require_token"):
        print("[clavis-agent] security warning: loopback API is unauthenticated; "
              "set security.require_token=true to require the token", flush=True)
    else:
        print("[clavis-agent] security: loopback commands require the token "
              f"from {STATE_DIR / 'api-token'}", flush=True)
    print(f"[clavis-agent] listening on http://{HOST}:{PORT} and "
          f"unix:{unix_path if unix_started else 'off'}; "
          f"config={CONFIG_PATH}", flush=True)
    interaction_cfg = (config.get("interaction")
                       if isinstance(config.get("interaction"), dict) else {})
    if interaction_cfg.get("resume_on_start") is True:
        def resume_interaction():
            try:
                replayed = interaction_runtime().resume_pending()
                failed = sum(1 for item in replayed if item.get("error"))
                print(f"[clavis-agent] interaction resume: {len(replayed)} replayed, "
                      f"{failed} failed", flush=True)
            except Exception as error:
                print(f"[clavis-agent] interaction resume failed: {error}", flush=True)
        servers.start_background(resume_interaction, name="clavis-interaction-resume")
    try:
        servers.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        drained = _finish_daemon_shutdown(servers)
        if not drained:
            print("[clavis-agent] shutdown deadline exceeded; active work may require recovery",
                  file=sys.stderr, flush=True)
    return 0 if drained else 1


if __name__ == "__main__":
    raise SystemExit(main())
