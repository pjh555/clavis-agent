"""Tool catalog: model-facing capability specs, independent of the daemon."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .desktop.targets import task_backends
from .desktop.tools import register_tree_tools
from .platform_tools import EARLY_TOOL_HANDLERS, TOOL_HANDLERS


@dataclass(frozen=True)
class ToolCatalogServices:
    computer_config: Callable[[dict], dict]
    section_enabled: Callable[[dict, str], bool]
    deepseek_ready: Callable[[dict], bool]
    discover_skills: Callable[[dict], list[dict]]
    mcp_all_tools: Callable[[dict], list[dict]]
    mcp_config: Callable[[dict], dict]
    mcp_summary: Callable[[dict], list[dict]]
    mcp_allowed: Callable[[str, dict], bool]
    session_attachments: Callable[[str], set[str]]


def tool_specs(services: ToolCatalogServices, config: dict, session_id: str = "") -> list[dict]:
    cc = services.computer_config(config)
    if cc.get("enabled") is False:
        return []
    specs = []

    def add(name, description, parameters):
        # A spec must have a registered handler; otherwise the model is offered
        # a tool that would fail at dispatch. The registry is the single source
        # of truth for executable capabilities.
        if (name not in TOOL_HANDLERS and name not in EARLY_TOOL_HANDLERS
                and not name.startswith("office_") and not name.startswith("mcp__")):
            return
        specs.append({"type": "function", "function": {"name": name, "description": description,
                                                         "parameters": parameters}})

    if cc.get("allow_launch", True):
        add("list_installed_apps", "List or search applications installed in the user's desktop environment. "
            "Use this before opening an app when the user mentions an application by name; installed apps may "
            "not have an open window yet.",
            {"type": "object", "properties": {"query": {"type": "string",
                                                        "description": "Optional name/id substring, e.g. QQ音乐"},
                                              "limit": {"type": "integer", "description": "Maximum results"}},
             "additionalProperties": False})

    if cc.get("allow_android", True):
        add("android_list_apps", "List Android/Droidloom applications and their package/component names.",
            {"type": "object", "properties": {"query": {"type": "string",
                                                        "description": "Optional app/package substring"}},
             "additionalProperties": False})
        add("android_current_activity", "Show the current Android foreground activity.",
            {"type": "object", "properties": {}, "additionalProperties": False})
        add("android_ui_dump", "Dump the current Android application UI hierarchy. Use the returned "
            "node text/description/center coordinates to understand and operate inside an app.",
            {"type": "object", "properties": {}, "additionalProperties": False})
        add("android_tap", "Tap an Android screen coordinate. Coordinates are in the Android UI bounds, "
            "not the host window pixels.",
            {"type": "object", "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}},
             "required": ["x", "y"], "additionalProperties": False})
        add("android_find_and_tap", "Find a text/description in the current Android UI and tap its center. "
            "Use this as the primary way to operate an Android app.",
            {"type": "object", "properties": {"query": {"type": "string",
                                                        "description": "Visible text, content description, or resource id"}},
             "required": ["query"], "additionalProperties": False})
        add("android_swipe", "Swipe in the current Android application between two Android coordinates.",
            {"type": "object", "properties": {"x1": {"type": "integer"}, "y1": {"type": "integer"},
                                              "x2": {"type": "integer"}, "y2": {"type": "integer"},
                                              "duration_ms": {"type": "integer"}},
             "required": ["x1", "y1", "x2", "y2"], "additionalProperties": False})
        add("android_keyevent", "Send an Android keyevent by name (home, back, enter, tab, search, "
            "power, volumeup, volumedown, up, down, left, right) or numeric keycode.",
            {"type": "object", "properties": {"key": {"type": "string"}},
             "required": ["key"], "additionalProperties": False})
        add("android_input_text", "Type ASCII text into the focused Android input field. For Chinese "
            "text, use the app's own search UI or clipboard where available.",
            {"type": "object", "properties": {"text": {"type": "string"}},
             "required": ["text"], "additionalProperties": False})
        add("android_screenshot", "Capture a screenshot of the current Android app and return the local "
            "PNG path. The image can be inspected by the user or a vision-capable model.",
            {"type": "object", "properties": {}, "additionalProperties": False})
        add("android_semantic", "Operate the current Android app from a natural-language goal. "
            "It reads the accessibility tree (mobile-mcp when available, ADB uiautomator fallback), "
            "plans one precise step, executes it, and returns the next screen. Call it repeatedly for "
            "multi-step flows such as opening an app, searching, tapping and typing. Risky actions "
            "such as payment or sending pause for user approval.",
            {"type": "object", "properties": {
                "goal": {"type": "string", "description": "User goal, e.g. 打开QQ并点击切换账号"}},
             "required": ["goal"], "additionalProperties": False})

    backends = task_backends(cc)
    if backends:
        add("app_task", "Complete a multi-step app goal, not just open an app. Use this for requests "
            "like '打开QQ音乐播放许嵩的歌', '在QQ里搜索并打开...' or other open/search/tap/type/play "
            "flows. It plans and executes steps, observes after each step, handles common Android "
            "app popups, and verifies playback when possible. Risky goals pause for user approval. "
            "For structured desktop controls use desktop_ui_tree and desktop_ui_action first.",
            {"type": "object", "properties": {
                "goal": {"type": "string", "description": "Complete app goal in natural language"},
                "backend": {"type": "string", "enum": backends, "description": "Optional backend; auto chooses Android for mobile apps"},
                "max_steps": {"type": "integer", "minimum": 1, "maximum": 12}},
             "required": ["goal"] if "auto" in backends else ["goal", "backend"], "additionalProperties": False})

    register_tree_tools(add, cc)
    if cc.get("allow_windows", True):
        add("list_windows", "List open Niri windows with id, title, app_id, focused state and pid when available. "
            "Use pid:<pid> to inspect a specific application with desktop_ui_tree. "
            "Call this before focusing or closing a window.",
            {"type": "object", "properties": {}, "additionalProperties": False})
        add("list_monitors", "List connected monitors/outputs with name, size and focused state. "
            "Use this before moving a window to another screen.",
            {"type": "object", "properties": {}, "additionalProperties": False})
        add("focus_monitor", "Focus a monitor by direction (left/right/up/down/next/previous) or by name.",
            {"type": "object", "properties": {
                "direction": {"type": "string", "enum": ["left", "right", "up", "down", "next", "previous"]},
                "name": {"type": "string", "description": "Monitor/output name from list_monitors"}},
             "additionalProperties": False})
        add("move_window_to_monitor", "Move the focused window to another monitor by direction or name.",
            {"type": "object", "properties": {
                "direction": {"type": "string", "enum": ["left", "right", "up", "down", "next", "previous"]},
                "name": {"type": "string", "description": "Monitor/output name from list_monitors"}},
             "additionalProperties": False})
        add("focus_window", "Focus an open Niri window by id, title, or app query.",
            {"type": "object", "properties": {
                "id": {"type": "integer", "description": "Niri window id"},
                "title": {"type": "string", "description": "Window title or app name to locate"},
                "query": {"type": "string", "description": "Alias of title"}},
             "additionalProperties": False})
        add("close_window", "Close an open Niri window by its numeric id.",
            {"type": "object", "properties": {"id": {"type": "integer", "description": "Niri window id"}},
             "required": ["id"], "additionalProperties": False})
        add("toggle_fullscreen", "Toggle fullscreen for an open Niri window by its numeric id.",
            {"type": "object", "properties": {"id": {"type": "integer", "description": "Niri window id"}},
             "required": ["id"], "additionalProperties": False})

    if cc.get("allow_launch", True):
        add("open_app", "Launch one installed application by exact desktop ID or name from list_installed_apps.",
            {"type": "object", "properties": {"app_id": {"type": "string", "minLength": 1}},
             "required": ["app_id"], "additionalProperties": False})
        add("open_url", "Open a URL in the user's default browser.",
            {"type": "object", "properties": {"url": {"type": "string", "description": "http(s) URL"}},
             "required": ["url"], "additionalProperties": False})

    if cc.get("allow_documents", True):
        add("create_document", "Create a Word (.docx), PowerPoint (.pptx), PDF or web page (.html) "
            "document on the user's machine from markdown content. Headings, paragraphs, "
            "bold/italic and lists are supported; for pptx each '# ' heading starts a new slide. "
            "The html format produces a standalone web page that can be previewed in the chat and "
            "opened in a browser. Relative filenames are saved under ~/Documents. Set open=true to "
            "open the file after creating it.",
            {"type": "object", "properties": {
                "format": {"type": "string", "enum": ["docx", "pptx", "pdf", "html"],
                           "description": "Target document format"},
                "filename": {"type": "string",
                             "description": "Output file name, e.g. 周报.docx; default auto name in ~/Documents"},
                "title": {"type": "string", "description": "Document title"},
                "content": {"type": "string", "description": "Document body in markdown"},
                "open": {"type": "boolean", "description": "Open the generated file when done"}},
             "required": ["format", "content"], "additionalProperties": False})

        office_cfg = config.get("office") if isinstance(config.get("office"), dict) else {}
        if office_cfg.get("enabled", True):
            office_style = {
                "type": "object",
                "properties": {
                    "font_family": {"type": "string"},
                    "font_size": {"type": "number", "minimum": 6, "maximum": 96},
                    "bold": {"type": "boolean"},
                    "italic": {"type": "boolean"},
                    "underline": {"type": "boolean"},
                    "color": {"type": "string", "description": "CSS color or #RRGGBB"},
                    "background": {"type": "string", "description": "CSS color or #RRGGBB"},
                    "alignment": {"type": "string",
                                  "enum": ["left", "center", "right", "justify"]},
                    "heading": {"type": "integer", "minimum": 0, "maximum": 6},
                    "list": {"type": "string",
                             "enum": ["", "bullet", "numbered", "unordered", "ordered"]},
                    "line_spacing": {"type": "number", "minimum": 0.8, "maximum": 4},
                    "space_before": {"type": "number", "minimum": 0, "maximum": 144},
                    "space_after": {"type": "number", "minimum": 0, "maximum": 144},
                    "first_line_indent": {"type": "number", "minimum": -72, "maximum": 144},
                    "border_color": {"type": "string"},
                    "as_table": {"type": "boolean"},
                    "header_rows": {"type": "integer", "minimum": 0},
                },
                "additionalProperties": False,
            }
            window_property = {
                "window_id": {"type": "string",
                              "description": "Optional Niri window id; normally omit to use the active Office document"},
            }
            add("office_get_status", "Check whether WPS, LibreOffice or OnlyOffice is installed "
                "and report visible launcher and editable document windows. This is read-only. "
                "Use it when Office is installed but no document context is available.",
                {"type": "object", "properties": {}, "additionalProperties": False})
            add("office_get_context", "Inspect the current caret or selection in the active WPS, "
                "LibreOffice or OnlyOffice document. It reports whether the user selected text, "
                "cells or an image and returns an exported image path when applicable. Call this "
                "before editing when the request refers to 'here', 'this selection' or 'this image'.",
                {"type": "object", "properties": dict(window_property),
                 "additionalProperties": False})
            add("office_insert_text", "Insert or replace rich text exactly at the current Office "
                "caret/selection. Use this instead of type_text for Word/Writer documents. The style "
                "supports font, size, emphasis, colors, alignment, headings, lists and paragraph spacing.",
                {"type": "object", "properties": {
                    "text": {"type": "string", "description": "Final text to insert"},
                    "style": office_style,
                    **window_property,
                }, "required": ["text"], "additionalProperties": False})
            add("office_insert_table", "Insert a formatted table at the current Word/Writer caret "
                "or paste a rectangular data set at the current Excel/Calc cell. Values beginning "
                "with '=' remain spreadsheet formulas.",
                {"type": "object", "properties": {
                    "rows": {"type": "array", "items": {"type": "array", "items": {}},
                             "maxItems": 500},
                    "header_rows": {"type": "integer", "minimum": 0},
                    "style": office_style,
                    **window_property,
                }, "required": ["rows"], "additionalProperties": False})
            add("office_format_selection", "Apply typography and paragraph/cell formatting to the "
                "text or rectangular cell range the user selected in the active Office document. "
                "Do not call it without an explicit selection; use office_get_context first.",
                {"type": "object", "properties": {
                    "style": office_style,
                    **window_property,
                }, "required": ["style"], "additionalProperties": False})
            add("office_insert_image", "Insert a local image at the current Office caret with optional "
                "size, alignment, caption and alt text. Use the path returned by an attachment, "
                "screenshot, image generation or image edit operation.",
                {"type": "object", "properties": {
                    "path": {"type": "string"},
                    "width": {"type": "integer", "minimum": 1, "maximum": 4096},
                    "height": {"type": "integer", "minimum": 1, "maximum": 4096},
                    "alignment": {"type": "string", "enum": ["left", "center", "right"]},
                    "caption": {"type": "string"},
                    "alt_text": {"type": "string"},
                    **window_property,
                }, "required": ["path"], "additionalProperties": False})
            add("office_edit_selected_image", "Edit the image currently selected in an Office "
                "document with the configured AI image editor, then replace it in place. The selected "
                "image is uploaded to that configured provider unless a local command is configured. "
                "This is destructive and always requires user confirmation.",
                {"type": "object", "properties": {
                    "prompt": {"type": "string", "description": "Precise requested visual changes"},
                    "mask": {"type": "string", "description": "Optional local mask image path"},
                    **window_property,
                }, "required": ["prompt"], "additionalProperties": False})

    if cc.get("allow_web", True):
        add("web_search", "Search the public web (Bing, with Baidu fallback) and return titles, "
            "URLs and snippets. Use for current events, news, prices, software versions, weather "
            "and any fact you are unsure about.",
            {"type": "object", "properties": {
                "query": {"type": "string", "description": "Search keywords, Chinese or English"},
                "limit": {"type": "integer", "description": "Maximum results (default 6)"}},
             "required": ["query"], "additionalProperties": False})
        add("read_url", "Fetch a web page and return its text content (HTML converted to plain "
            "text, capped). Use after web_search to read a promising result in detail.",
            {"type": "object", "properties": {
                "url": {"type": "string", "description": "http(s) URL to read"}},
             "required": ["url"], "additionalProperties": False})

    if cc.get("allow_config", True):
        existing_servers = "；".join(
            f"{row['name']}（{'启用' if row['enabled'] else '停用'}"
            f"{'，' + str(row['tool_count']) + ' 个工具' if row['tool_count'] else ''}）"
            for row in services.mcp_summary(config)) or "（无）"
        existing_skills = "；".join(
            f"{item['name']}（{'启用' if item['enabled'] else '停用'}）"
            for item in services.discover_skills(config)) or "（无）"
        add("manage_mcp", "Manage the user's MCP server settings from the conversation: list, add, "
            "update, remove, enable or disable MCP servers. Use a stdio command (e.g. "
            "'npx -y @modelcontextprotocol/server-memory') or a streamable HTTP url. Changes are "
            "saved to settings and appear in Settings → Agent → MCP servers. Always call this "
            "tool to apply a change (enable/disable/remove/add) instead of only describing it. "
            "Existing servers: " + existing_servers + ".",
            {"type": "object", "properties": {
                "action": {"type": "string",
                           "enum": ["list", "add", "update", "remove", "enable", "disable"]},
                "name": {"type": "string", "description": "Server name (settings key)"},
                "command": {"type": "string", "description": "stdio launch command"},
                "url": {"type": "string", "description": "Streamable HTTP MCP endpoint"},
                "args": {"type": "array", "items": {"type": "string"},
                         "description": "Extra stdio arguments"},
                "env": {"type": "object", "description": "Environment variables for the server"},
                "enabled": {"type": "boolean", "description": "Enable the server"}},
             "required": ["action"], "additionalProperties": False})
        add("manage_skill", "Manage the user's Agent skills (SKILL.md instruction folders) from the "
            "conversation: list, create, update, remove, enable or disable. Skills live in "
            "~/.local/share/clavis-agent/skills and appear in Settings → Agent → Agent skills. "
            "Always call this tool to apply a change (enable/disable/remove/create/update) "
            "instead of only describing it. Call load_skill afterwards to use a new skill's "
            "instructions. Existing skills: " + existing_skills + ".",
            {"type": "object", "properties": {
                "action": {"type": "string",
                           "enum": ["list", "create", "update", "remove", "enable", "disable"]},
                "name": {"type": "string",
                         "description": "Skill name: lowercase letters, digits, - or _"},
                "description": {"type": "string",
                                "description": "Short description shown in the skill index"},
                "content": {"type": "string",
                            "description": "Skill instructions in markdown (SKILL.md body)"},
                "enabled": {"type": "boolean", "description": "Enable the skill"}},
             "required": ["action"], "additionalProperties": False})

    add("delegate_subagents",
        "Delegate bounded independent subtasks to isolated child agents. Each "
        "child has its own session and tool allowlist, and returns a result "
        "that you must synthesize into the final answer. Use this for "
        "parallel research or review; do not delegate the final user reply.",
        {"type": "object", "properties": {
            "goal": {"type": "string",
                     "description": "Shared goal for the delegated work"},
            "subagents": {"type": "array", "minItems": 1, "maxItems": 4,
                          "items": {
                              "type": "object", "properties": {
                                  "name": {"type": "string"},
                                  "system": {"type": "string",
                                             "description": "Optional child role instructions"},
                                  "tools": {"type": "array",
                                            "items": {"type": "string"},
                                            "description": "Capability names the child may use"},
                                  "max_steps": {"type": "integer", "minimum": 1,
                                                "maximum": 24},
                                  "max_seconds": {"type": "number", "minimum": 1,
                                                  "maximum": 300},
                                  "model": {"type": "string"},
                                  "provider": {"type": "string"}},
                              "required": ["name"],
                              "additionalProperties": False}},
        },
         "required": ["goal", "subagents"],
         "additionalProperties": False})

    if services.mcp_config(config).get("enabled") is not False:
        # Only advertise MCP tools the extension policy would actually allow;
        # otherwise the model keeps calling tools that are denied at execution.
        specs.extend(spec for spec in services.mcp_all_tools(config)
                     if services.mcp_allowed(spec["function"]["name"], config))

    skill_index = services.discover_skills(config)
    if skill_index:
        summary = "；".join(f"{item['name']} — {item['description'] or '（无描述）'}"
                            for item in skill_index if item["enabled"])
        add("load_skill", "Load the full instructions of a user-installed skill before doing that "
            "kind of task. Available skills: " + summary[:3000],
            {"type": "object", "properties": {
                "name": {"type": "string", "description": "Skill name"},
                "resource": {"type": "string",
                             "description": "Optional file inside the skill folder to read"}},
             "required": ["name"], "additionalProperties": False})

    if cc.get("allow_input", True):
        add("type_text", "Type text into the currently focused application using the Wayland input method.",
            {"type": "object", "properties": {"text": {"type": "string", "description": "Text to type"}},
             "required": ["text"], "additionalProperties": False})
        add("key_combo", "Press a keyboard shortcut in the focused app, e.g. keys [\"ctrl\",\"l\"] "
            "or [\"ctrl\",\"shift\",\"t\"]. Use this to navigate app menus and browser chrome.",
            {"type": "object", "properties": {
                "keys": {"type": "array", "items": {"type": "string"},
                         "description": "Modifiers followed by one key, e.g. [\"ctrl\",\"f\"]"}},
             "required": ["keys"], "additionalProperties": False})
        add("desktop_move", "Move the desktop pointer to a coordinate or a grounded a11y/window control.",
            {"type": "object", "properties": {
                "x": {"type": "integer"}, "y": {"type": "integer"},
                "query": {"type": "string", "description": "Control text or window title"},
                "title": {"type": "string", "description": "Alias of query"}},
             "additionalProperties": False})
        add("desktop_click", "Click a coordinate or a grounded a11y/window control. "
            "Requires ydotoold. This can activate arbitrary UI; use only when the user asked for it.",
            {"type": "object", "properties": {
                "x": {"type": "integer"}, "y": {"type": "integer"},
                "query": {"type": "string", "description": "Control text or window title"},
                "title": {"type": "string", "description": "Alias of query"},
                "button": {"type": "string", "enum": ["left", "right", "middle"]}},
             "additionalProperties": False})
        add("press_key", "Press one key in the currently focused application. Examples: Return, Escape, "
            "Tab, BackSpace, Left, Right, Up, Down. Use type_text for normal text.",
            {"type": "object", "properties": {"key": {"type": "string", "description": "wtype key name"}},
             "required": ["key"], "additionalProperties": False})

    if cc.get("allow_clipboard", True):
        add("set_clipboard", "Put text on the Wayland clipboard.",
            {"type": "object", "properties": {"text": {"type": "string", "description": "Clipboard text"}},
             "required": ["text"], "additionalProperties": False})
        add("get_clipboard", "Read the current Wayland clipboard as text.",
            {"type": "object", "properties": {}, "additionalProperties": False})
        add("read_focused_app_text", "Read the visible text of the focused app (or a window by id) "
            "by sending Ctrl+A / Ctrl+C and restoring the clipboard. Works for browsers, chat apps "
            "and other apps that support text selection. Use this before summarizing a page or chat.",
            {"type": "object", "properties": {
                "window_id": {"type": "integer", "description": "Optional Niri window id"},
                "max_chars": {"type": "integer", "description": "Maximum characters"}},
             "additionalProperties": False})

    if cc.get("allow_audio", True):
        add("list_audio_devices", "List the current PipeWire/PulseAudio output devices and the default sink.",
            {"type": "object", "properties": {}, "additionalProperties": False})
        add("set_default_audio_device", "Select the default audio output device by its sink name from "
            "list_audio_devices.",
            {"type": "object", "properties": {"name": {"type": "string",
                                                       "description": "PulseAudio/PipeWire sink name"}},
             "required": ["name"], "additionalProperties": False})
        add("set_audio_volume", "Set the default audio output volume as a percentage (0-150).",
            {"type": "object", "properties": {"percent": {"type": "integer",
                                                          "description": "Volume percentage"}},
             "required": ["percent"], "additionalProperties": False})

    if cc.get("allow_translate", True) and services.section_enabled(config, "translation"):
        add("capture_screen", "Capture the current desktop screen or a rectangular region to a local "
            "PNG. Geometry uses WxH+X+Y in global screen coordinates. Use this before translating or "
            "describing what is visible.",
            {"type": "object", "properties": {
                "geometry": {"type": "string", "description": "Optional WxH+X+Y region; full screen when omitted"},
                "screen": {"type": "string", "description": "Optional screen name"}},
             "additionalProperties": False})
        add("translate_text", "Translate text into the user's target language (default Chinese). "
            "Use this for selections, clipboard content or quoted text. Returns only the translation.",
            {"type": "object", "properties": {
                "text": {"type": "string", "description": "Text to translate"},
                "target_language": {"type": "string", "description": "Target such as zh, en, ja; defaults to settings"},
                "source_language": {"type": "string", "description": "Source language or auto"},
                "style": {"type": "string", "description": "natural, literal, concise, ui"}},
             "required": ["text"], "additionalProperties": False})
        add("translate_screen", "Capture the screen or a selected region, OCR it, and translate the "
            "recognized text. This is the screen-translation path used by the selection lens.",
            {"type": "object", "properties": {
                "geometry": {"type": "string", "description": "Optional WxH+X+Y region; full screen when omitted"},
                "target_language": {"type": "string", "description": "Target language, e.g. zh or en"},
                "source_language": {"type": "string", "description": "Source language or auto"},
                "screen": {"type": "string", "description": "Optional screen name"}},
             "additionalProperties": False})
        add("analyze_image", "Describe an image or screenshot with a vision-capable model and read "
            "its visible text. Use it for browser images, photos and UI screenshots.",
            {"type": "object", "properties": {
                "path": {"type": "string", "description": "Local image path"},
                "prompt": {"type": "string", "description": "Optional question about the image"}},
             "required": ["path"], "additionalProperties": False})
    if cc.get("allow_windows", True):
        add("annotate_document", "Read the focused document/page and highlight 3-6 key lines. "
            "Use this when the user asks to 圈重点 / highlight important parts of an open PDF, "
            "Word or slide deck. The shell draws the highlights over the focused output.",
            {"type": "object", "properties": {
                "goal": {"type": "string", "description": "What to focus on, e.g. financial risks or key conclusions"}},
             "additionalProperties": False})

    if cc.get("allow_transfer", True) and services.section_enabled(config, "transfer"):
        add("list_transfer_devices", "List devices available for file transfer (phone over wireless ADB "
            "or the MiShare receiver) and the configured receive directory.",
            {"type": "object", "properties": {}, "additionalProperties": False})
        add("send_file_to_device", "Send a local file to a connected phone. The remote name is "
            "sanitised and stays inside the configured download directory. Use list_transfer_devices "
            "first when the target is ambiguous.",
            {"type": "object", "properties": {
                "path": {"type": "string", "description": "Local file path"},
                "device": {"type": "string", "description": "Device serial from list_transfer_devices"},
                "remote_dir": {"type": "string", "description": "Optional phone directory"}},
             "required": ["path"], "additionalProperties": False})
        add("pull_file_from_device", "Pull a file from a connected phone into the local Downloads "
            "directory (or a specified local directory).",
            {"type": "object", "properties": {
                "remote_path": {"type": "string", "description": "Absolute path on the phone"},
                "device": {"type": "string", "description": "Device serial"},
                "local_dir": {"type": "string", "description": "Local destination directory"}},
             "required": ["remote_path"], "additionalProperties": False})
        add("receive_files_from_phone", "Start the MiShare receive flow for a phone on the same Wi-Fi. "
            "Requires transfer.mishare_script to be configured; the phone still needs to confirm the "
            "share in its system share panel.",
            {"type": "object", "properties": {
                "phone_ip": {"type": "string", "description": "Phone IP; defaults to settings"},
                "port": {"type": "integer", "description": "MiShare port, usually 7236"}},
             "additionalProperties": False})

    if cc.get("allow_shell", False):
        add("run_shell", "Run a shell command on the user's machine. Only available when the user has "
            "explicitly enabled shell access in Agent settings. Prefer the narrow desktop tools first.",
            {"type": "object", "properties": {"command": {"type": "string",
                                                          "description": "Shell command to execute"}},
             "required": ["command"], "additionalProperties": False})
    if services.session_attachments(session_id):
        add("read_attachment", "Read the text content of a file the user attached in this session. "
            "Text files are returned verbatim; PDF and Office documents (docx/pptx/xlsx) are "
            "extracted locally, and scanned documents without a text layer are sent to the OCR "
            "service. Only paths registered by the user's attachments are allowed.",
            {"type": "object", "properties": {"path": {"type": "string",
                                                       "description": "Attachment path from the session"}},
             "required": ["path"], "additionalProperties": False})
    if services.deepseek_ready(config):
        add("ocr_image", "Recognize the text in an image or document with the OCR service and return "
            "the recognized text page by page. Use it for screenshots, scanned pages or pictures "
            "whose text must be read exactly. Only paths registered by the user's attachments or "
            "produced by the android_screenshot tool are allowed.",
            {"type": "object", "properties": {
                "path": {"type": "string", "description": "Local path of the image or document"},
                "purpose": {"type": "string", "enum": ["text_recognition", "rich_layout_recognition"],
                            "description": "text_recognition keeps only the text; "
                                           "rich_layout_recognition also keeps layout and figures"}},
             "required": ["path"], "additionalProperties": False})
    return specs
