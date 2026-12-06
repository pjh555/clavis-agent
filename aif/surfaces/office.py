"""Cursor-aware collaborative editing for desktop office applications.

The first implementation deliberately uses the Wayland clipboard and standard
editing shortcuts.  That gives WPS, LibreOffice and OnlyOffice one dependable
baseline while keeping the public capability contract independent from a
specific office SDK.  A future UNO/WPS adapter can implement the same methods
without changing the Agent tools.

All mutating operations target the current caret or selection.  The service
refuses to paste into a non-office window and restores the user's clipboard
after each operation.
"""
from __future__ import annotations

import base64
import html
import io
import json
import os
import re
import shlex
import subprocess
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..transport import MultipartFile, post_multipart, request


OFFICE_APP_WORDS = (
    "wps", "wpsoffice", "et", "wpp", "libreoffice", "soffice", "onlyoffice", "writer",
    "calc", "impress", "winword", "excel", "powerpoint", "powerpnt",
)
WPS_FLATPAK_ID = "cn.wps.wps_365"
WPS_LAUNCHER_TITLES = {"wps office", "wpsoffice"}
OFFICE_SUFFIXES = (
    ".doc", ".docx", ".odt", ".rtf", ".xls", ".xlsx", ".ods", ".csv",
    ".ppt", ".pptx", ".odp",
)
SAFE_MIME_TYPES = (
    "image/png", "image/jpeg", "text/html", "text/plain;charset=utf-8", "text/plain",
)
COLOR_RE = re.compile(r"^(?:#[0-9a-fA-F]{3}|#[0-9a-fA-F]{6}|[a-zA-Z]{3,20})$")
FONT_RE = re.compile(r"^[\w\- ,.'\u3400-\u9fff]{1,80}$", re.UNICODE)


def is_office_window(app_id: str, title: str = "") -> bool:
    app_value = str(app_id or "").lower()
    title_value = str(title or "").lower().strip()
    app_tokens = {part for part in re.split(r"[^a-z0-9]+", app_value) if part}
    if app_tokens.intersection({
        "firefox", "chrome", "chromium", "brave", "vivaldi", "edge", "opera",
        "kitty", "alacritty", "wezterm", "konsole", "terminal",
    }):
        return False
    known_app = bool(app_tokens.intersection(OFFICE_APP_WORDS)) or any(
        product in app_value for product in ("libreoffice", "onlyoffice", "soffice", "winword")
    )
    branded_title = any(product in title_value for product in (
        "wps office", "wps writer", "wps spreadsheet", "libreoffice", "onlyoffice",
        "microsoft word", "microsoft excel", "microsoft powerpoint",
    ))
    return known_app or branded_title or any(
        title_value.endswith(suffix) for suffix in OFFICE_SUFFIXES
    )


def is_editable_office_window(app_id: str, title: str = "") -> bool:
    """Reject suite launchers while accepting actual document windows."""
    if not is_office_window(app_id, title):
        return False
    app_value = str(app_id or "").lower().strip()
    title_value = str(title or "").lower().strip()
    if app_value in ("wpsoffice", WPS_FLATPAK_ID) and title_value in WPS_LAUNCHER_TITLES:
        return False
    return True


def _number(value: Any, default: float, minimum: float, maximum: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(maximum, parsed))


def _color(value: Any) -> str:
    value = str(value or "").strip()
    return value if COLOR_RE.match(value) else ""


def _font(value: Any) -> str:
    value = str(value or "").strip()
    return value if FONT_RE.match(value) else ""


def _norm(value: str) -> str:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n+", "\n", text)
    return text.strip()


def _readable_selection(value: str) -> str:
    """WPS can expose an HTML fragment through the text/plain clipboard type."""
    text = str(value or "")
    lower = text[:2000].lower()
    if "<html" not in lower and "<p " not in lower and "<span" not in lower:
        return text
    text = re.sub(r"<(head|style)[^>]*>.*?</\1>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _css(style: Mapping[str, Any] | None, *, paragraph: bool = True) -> str:
    style = style or {}
    declarations: list[str] = []
    font = _font(style.get("font_family"))
    if font:
        declarations.append(f"font-family:{font}")
    if style.get("font_size") not in (None, ""):
        declarations.append(f"font-size:{_number(style.get('font_size'), 11, 6, 96):g}pt")
    if bool(style.get("bold")):
        declarations.append("font-weight:700")
    if bool(style.get("italic")):
        declarations.append("font-style:italic")
    if bool(style.get("underline")):
        declarations.append("text-decoration:underline")
    color = _color(style.get("color"))
    background = _color(style.get("background"))
    if color:
        declarations.append(f"color:{color}")
    if background:
        declarations.append(f"background-color:{background}")
    if paragraph:
        alignment = str(style.get("alignment") or "").lower()
        if alignment in ("left", "center", "right", "justify"):
            declarations.append(f"text-align:{alignment}")
        if style.get("line_spacing") not in (None, ""):
            declarations.append(
                f"line-height:{_number(style.get('line_spacing'), 1.5, 0.8, 4):g}"
            )
        if style.get("space_before") not in (None, ""):
            declarations.append(
                f"margin-top:{_number(style.get('space_before'), 0, 0, 144):g}pt"
            )
        if style.get("space_after") not in (None, ""):
            declarations.append(
                f"margin-bottom:{_number(style.get('space_after'), 0, 0, 144):g}pt"
            )
        if style.get("first_line_indent") not in (None, ""):
            declarations.append(
                f"text-indent:{_number(style.get('first_line_indent'), 0, -72, 144):g}pt"
            )
    return ";".join(declarations)


def _html_document(fragment: str) -> bytes:
    value = (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\"></head><body>"
        "<!--StartFragment-->" + fragment + "<!--EndFragment--></body></html>"
    )
    return value.encode("utf-8")


def build_rich_text_html(text: str, style: Mapping[str, Any] | None = None) -> bytes:
    """Build a safe HTML clipboard fragment for Writer-style applications."""
    style = dict(style or {})
    escaped_lines = [html.escape(line) for line in str(text or "").splitlines()] or [""]
    list_kind = str(style.get("list") or "").lower()
    css = _css(style)
    if list_kind in ("bullet", "unordered", "numbered", "ordered"):
        tag = "ol" if list_kind in ("numbered", "ordered") else "ul"
        items = "".join(f"<li>{line}</li>" for line in escaped_lines if line.strip())
        fragment = f"<{tag} style=\"{css}\">{items}</{tag}>"
    else:
        heading = int(_number(style.get("heading"), 0, 0, 6))
        tag = f"h{heading}" if heading else "p"
        content = "<br>".join(escaped_lines)
        fragment = f"<{tag} style=\"{css}\">{content}</{tag}>"
    return _html_document(fragment)


def build_table_html(rows: Sequence[Sequence[Any]], style: Mapping[str, Any] | None = None,
                     *, header_rows: int = 1) -> bytes:
    """Build a bounded table fragment accepted by Writer and spreadsheet apps."""
    if not rows:
        raise ValueError("表格不能为空")
    if len(rows) > 500:
        raise ValueError("一次最多插入 500 行")
    width = max((len(row) for row in rows), default=0)
    if width < 1 or width > 100:
        raise ValueError("一次最多插入 100 列")
    style = dict(style or {})
    border = _color(style.get("border_color")) or "#b8b8b8"
    cell_css = _css(style, paragraph=False)
    table_css = "border-collapse:collapse"
    if str(style.get("alignment") or "").lower() == "center":
        table_css += ";margin-left:auto;margin-right:auto"
    parts = [f"<table style=\"{table_css}\">"]
    header_rows = max(0, min(len(rows), int(header_rows or 0)))
    for row_index, row in enumerate(rows):
        parts.append("<tr>")
        for value in list(row) + [""] * (width - len(row)):
            tag = "th" if row_index < header_rows else "td"
            background = "background:#f1f3f4;" if tag == "th" else ""
            parts.append(
                f"<{tag} style=\"border:1px solid {border};padding:4pt 6pt;"
                f"{background}{cell_css}\">{html.escape(str(value if value is not None else ''))}</{tag}>"
            )
        parts.append("</tr>")
    parts.append("</table>")
    return _html_document("".join(parts))


def build_image_html(path: str | Path, options: Mapping[str, Any] | None = None) -> bytes:
    """Embed an image in a clipboard fragment with size, alignment and caption."""
    options = dict(options or {})
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise ValueError("图片不存在")
    if source.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("图片不能超过 32 MB")
    raw = source.read_bytes()
    mime = "image/png" if source.suffix.lower() == ".png" else "image/jpeg"
    if source.suffix.lower() not in (".png", ".jpg", ".jpeg"):
        try:
            from PIL import Image
            converted = io.BytesIO()
            with Image.open(source) as image:
                image.convert("RGBA").save(converted, format="PNG")
            raw = converted.getvalue()
            mime = "image/png"
        except Exception as error:
            raise ValueError("该图片格式不能插入；请先转换为 PNG 或 JPEG") from error
    encoded = base64.b64encode(raw).decode("ascii")
    width = options.get("width")
    height = options.get("height")
    size = ""
    if width not in (None, ""):
        size += f" width=\"{int(_number(width, 480, 1, 4096))}\""
    if height not in (None, ""):
        size += f" height=\"{int(_number(height, 320, 1, 4096))}\""
    alt = html.escape(str(options.get("alt_text") or ""), quote=True)
    alignment = str(options.get("alignment") or "left").lower()
    if alignment not in ("left", "center", "right"):
        alignment = "left"
    fragment = (
        f"<figure style=\"text-align:{alignment};margin:8pt 0\">"
        f"<img src=\"data:{mime};base64,{encoded}\" alt=\"{alt}\"{size}>"
    )
    caption = str(options.get("caption") or "").strip()
    if caption:
        fragment += f"<figcaption>{html.escape(caption)}</figcaption>"
    fragment += "</figure>"
    return _html_document(fragment)


@dataclass
class CommandResult:
    returncode: int = 0
    stdout: bytes = b""
    stderr: bytes = b""


def _default_runner(args: Sequence[str], *, input_data: bytes | None = None,
                    timeout: float = 20) -> CommandResult:
    completed = subprocess.run(
        list(args), input=input_data, capture_output=True, timeout=timeout, check=False
    )
    return CommandResult(completed.returncode, completed.stdout, completed.stderr)


@dataclass
class ClipboardSnapshot:
    mime: str = ""
    data: bytes = b""


@dataclass
class OfficeTarget:
    window_id: str
    app_id: str
    title: str
    focused: bool = False
    surface: str = "document"

    def to_dict(self) -> dict:
        return {
            "window_id": self.window_id, "app_id": self.app_id,
            "title": self.title, "focused": self.focused, "surface": self.surface,
        }


class OfficeCollaborationService:
    """Edit at the current office caret/selection through a portable baseline."""

    def __init__(self, state_dir: str | Path, *,
                 runner: Callable[..., CommandResult] | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.state_dir = Path(state_dir).expanduser()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.runner = runner or _default_runner
        self.sleep = sleep

    def _run(self, args: Sequence[str], *, input_data: bytes | None = None,
             timeout: float = 20) -> CommandResult:
        try:
            return self.runner(args, input_data=input_data, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as error:
            return CommandResult(1, b"", str(error).encode("utf-8", "replace"))

    def _windows(self, *, documents_only: bool = True) -> list[OfficeTarget]:
        result = self._run(["niri", "msg", "--json", "windows"])
        if result.returncode != 0:
            return []
        try:
            values = json.loads(result.stdout.decode("utf-8", "replace") or "[]")
        except ValueError:
            return []
        targets = []
        for value in values if isinstance(values, list) else []:
            if not isinstance(value, dict):
                continue
            app_id = str(value.get("app_id") or "")
            title = str(value.get("title") or "")
            if is_office_window(app_id, title):
                editable = is_editable_office_window(app_id, title)
                if documents_only and not editable:
                    continue
                targets.append(OfficeTarget(
                    window_id=str(value.get("id") or ""), app_id=app_id, title=title,
                    focused=bool(value.get("is_focused") or value.get("focused")),
                    surface="document" if editable else "launcher",
                ))
        return targets

    def status(self) -> dict:
        """Report installed providers and visible Office surfaces without editing."""
        native = self._run(["sh", "-c", "command -v wps || command -v et || command -v wpp"])
        flatpak = self._run(["flatpak", "info", WPS_FLATPAK_ID])
        windows = self._windows(documents_only=False)
        documents = [target for target in windows if target.surface == "document"]
        providers = []
        if native.returncode == 0:
            providers.append({
                "type": "native",
                "command": native.stdout.decode("utf-8", "replace").strip().splitlines()[0],
            })
        if flatpak.returncode == 0:
            providers.append({
                "type": "flatpak", "id": WPS_FLATPAK_ID,
                "commands": {"writer": "wps", "spreadsheet": "et", "presentation": "wpp"},
            })
        return {
            "ok": True,
            "installed": bool(providers),
            "providers": providers,
            "windows": [target.to_dict() for target in windows],
            "document_windows": [target.to_dict() for target in documents],
            "ready": bool(documents),
        }

    def target(self, window_id: str = "") -> OfficeTarget:
        targets = self._windows()
        if window_id:
            for target in targets:
                if target.window_id == str(window_id):
                    return target
            raise RuntimeError("指定窗口不是受支持的 Office 文档窗口")
        focused = [target for target in targets if target.focused]
        if len(focused) == 1:
            return focused[0]
        if len(targets) == 1:
            return targets[0]
        if not targets:
            launchers = self._windows(documents_only=False)
            if launchers:
                raise RuntimeError("WPS 已启动，但当前停留在首页；请打开文档并把光标放到目标位置")
            raise RuntimeError("没有找到 WPS、LibreOffice 或 OnlyOffice 文档窗口")
        raise RuntimeError("检测到多个 Office 窗口；请先点击目标文档后再试")

    def _focus(self, target: OfficeTarget) -> None:
        if target.focused:
            return
        result = self._run([
            "niri", "msg", "action", "focus-window", "--id", target.window_id,
        ])
        if result.returncode != 0:
            raise RuntimeError("无法聚焦目标 Office 窗口")
        self.sleep(0.08)

    def _key(self, key: str, modifiers: Sequence[str] = (),
             *, target: OfficeTarget | None = None) -> None:
        app = str(target.app_id if target else "").lower()
        if "wps" in app or "wpsoffice" in app:
            # WPS from Flathub runs through Xwayland; wtype does not reach it.
            # xdotool uses the X11 focus set by Niri and works with WPS.
            combo = "+".join(list(modifiers) + [key])
            result = self._run(["xdotool", "key", "--clearmodifiers", combo])
        else:
            command = ["wtype"]
            for modifier in modifiers:
                command += ["-M", modifier]
            command += ["-k", key]
            for modifier in reversed(tuple(modifiers)):
                command += ["-m", modifier]
            result = self._run(command)
        if result.returncode != 0:
            raise RuntimeError("无法向 Office 发送键盘操作")

    def _clipboard_types(self) -> list[str]:
        result = self._run(["wl-paste", "--list-types"])
        if result.returncode != 0:
            return []
        return [line.strip() for line in result.stdout.decode("utf-8", "replace").splitlines()
                if line.strip()]

    def _snapshot(self) -> ClipboardSnapshot:
        types = self._clipboard_types()
        for mime in SAFE_MIME_TYPES:
            if mime not in types:
                continue
            result = self._run(["wl-paste", "--type", mime])
            if result.returncode == 0:
                return ClipboardSnapshot(mime, result.stdout)
        return ClipboardSnapshot()

    def _set_clipboard(self, mime: str, data: bytes) -> None:
        result = self._run(["wl-copy", "--type", mime], input_data=data)
        if result.returncode != 0:
            raise RuntimeError("无法写入 Wayland 剪贴板")

    def _restore(self, snapshot: ClipboardSnapshot) -> None:
        if snapshot.mime:
            self._run(["wl-copy", "--type", snapshot.mime], input_data=snapshot.data)
        else:
            self._run(["wl-copy", "--clear"])

    def _paste(self, data: bytes, mime: str, target: OfficeTarget) -> None:
        snapshot = self._snapshot()
        try:
            self._focus(target)
            self._set_clipboard(mime, data)
            self._key("v", ("ctrl",), target=target)
            self.sleep(0.18)
        finally:
            self._restore(snapshot)

    def _selection_text(self, target: OfficeTarget) -> str:
        result = self._run(["wl-paste", "--type", "text/plain"])
        if result.returncode != 0:
            return ""
        return _readable_selection(result.stdout.decode("utf-8", "replace"))

    def find(self, text: str, *, window_id: str = "") -> OfficeTarget:
        """Use the application's Find command and verify the selected quote."""
        wanted = str(text or "").strip()
        if not wanted:
            raise ValueError("没有定位文字")
        target = self.target(window_id)
        snapshot = self._snapshot()
        try:
            self._focus(target)
            self._set_clipboard("text/plain", wanted.encode("utf-8"))
            self._key("f", ("ctrl",), target=target)
            self.sleep(0.50)
            self._key("v", ("ctrl",), target=target)
            self.sleep(0.40)
            self._key("Return", target=target)
            self.sleep(0.45)
            self._key("Escape", target=target)
            self.sleep(0.20)
            self._key("c", ("ctrl",), target=target)
            self.sleep(0.15)
            selected = self._selection_text(target)
            if _norm(selected) != _norm(wanted):
                raise RuntimeError("无法在文档中精确定位目标文字")
            return target
        finally:
            self._restore(snapshot)

    def execute_command(self, plan: Mapping[str, Any], *, window_id: str = "") -> dict:
        operation = str(plan.get("operation") or "").lower()
        scope = str(plan.get("scope") or "paragraph").lower()
        text = str(plan.get("text") or "")
        target_quote = str(plan.get("target") or plan.get("target_quote") or "").strip()
        target = self.target(window_id)
        if operation == "insert_at_caret":
            self._paste(build_rich_text_html(text), "text/html", target)
        elif operation == "append":
            self._focus(target)
            self._key("End", ("ctrl",), target=target)
            self._paste(build_rich_text_html("\n" + text), "text/html", target)
        else:
            if operation not in ("insert_before", "insert_after", "replace"):
                raise ValueError("未知的文档编辑动作")
            if not target_quote:
                raise ValueError("没有目标文字")
            target = self.find(target_quote, window_id=window_id)
            if operation == "replace":
                self._paste(build_rich_text_html(text), "text/html", target)
            else:
                self._key("Left" if operation == "insert_before" else "Right",
                         target=target)
                self.sleep(0.08)
                if scope in ("paragraph", "section"):
                    payload = (text + "\n") if operation == "insert_before" else ("\n" + text)
                else:
                    payload = (text + " ") if operation == "insert_before" else (" " + text)
                self._paste(build_rich_text_html(payload), "text/html", target)
        return {"ok": True, "target": target.to_dict(), "operation": operation,
                "scope": scope, "target_quote": target_quote,
                "chars": len(text), "anchor": "verified_find"}

    def undo(self, *, window_id: str = "") -> dict:
        target = self.target(window_id)
        self._focus(target)
        self._key("z", ("ctrl",), target=target)
        return {"ok": True, "target": target.to_dict(), "action": "undo"}

    def inspect_selection(self, *, window_id: str = "", save_image: bool = True) -> dict:
        target = self.target(window_id)
        snapshot = self._snapshot()
        selected: dict[str, Any] = {"kind": "caret", "text": "", "mime_types": []}
        try:
            self._focus(target)
            self._key("c", ("ctrl",), target=target)
            self.sleep(0.12)
            types = self._clipboard_types()
            selected["mime_types"] = types
            image_type = next((mime for mime in ("image/png", "image/jpeg") if mime in types), "")
            if image_type:
                result = self._run(["wl-paste", "--type", image_type])
                unchanged = snapshot.mime == image_type and snapshot.data == result.stdout
                if result.returncode == 0 and result.stdout and not unchanged:
                    selected["kind"] = "image"
                    selected["bytes"] = len(result.stdout)
                    if save_image:
                        suffix = ".png" if image_type == "image/png" else ".jpg"
                        path = self.state_dir / f"office-selection-{uuid.uuid4().hex}{suffix}"
                        path.write_bytes(result.stdout)
                        os.chmod(path, 0o600)
                        selected["path"] = str(path)
            if selected["kind"] != "image":
                for mime in ("text/plain;charset=utf-8", "text/plain"):
                    if mime not in types:
                        continue
                    result = self._run(["wl-paste", "--type", mime])
                    unchanged = snapshot.mime == mime and snapshot.data == result.stdout
                    if result.returncode == 0 and result.stdout and not unchanged:
                        text = _readable_selection(result.stdout.decode("utf-8", "replace"))
                        selected.update({"kind": "text", "text": text[:120000],
                                         "chars": len(text), "truncated": len(text) > 120000})
                        break
        finally:
            self._restore(snapshot)
        return {"ok": True, "target": target.to_dict(), "selection": selected,
                "anchor": "current_selection_or_caret"}

    def insert_text(self, text: str, style: Mapping[str, Any] | None = None, *,
                    window_id: str = "") -> dict:
        if not str(text):
            raise ValueError("没有要插入的文字")
        target = self.target(window_id)
        self._paste(build_rich_text_html(str(text), style), "text/html", target)
        return {"ok": True, "target": target.to_dict(), "inserted": "text",
                "chars": len(str(text)), "anchor": "current_selection_or_caret"}

    def insert_table(self, rows: Sequence[Sequence[Any]], style: Mapping[str, Any] | None = None,
                     *, header_rows: int = 1, window_id: str = "") -> dict:
        target = self.target(window_id)
        data = build_table_html(rows, style, header_rows=header_rows)
        self._paste(data, "text/html", target)
        return {"ok": True, "target": target.to_dict(), "inserted": "table",
                "rows": len(rows), "columns": max((len(row) for row in rows), default=0),
                "anchor": "current_selection_or_caret"}

    def insert_image(self, path: str, options: Mapping[str, Any] | None = None, *,
                     window_id: str = "") -> dict:
        target = self.target(window_id)
        data = build_image_html(path, options)
        self._paste(data, "text/html", target)
        return {"ok": True, "target": target.to_dict(), "inserted": "image",
                "path": str(Path(path).expanduser().resolve()),
                "anchor": "current_selection_or_caret"}

    def format_selection(self, style: Mapping[str, Any], *, window_id: str = "") -> dict:
        context = self.inspect_selection(window_id=window_id, save_image=False)
        selection = context["selection"]
        if selection.get("kind") != "text" or not selection.get("text"):
            raise RuntimeError("请先在文档中选中要排版的文字或单元格")
        text = str(selection["text"])
        target = self.target(window_id or str(context["target"].get("window_id") or ""))
        if "\t" in text or "\n" in text and style.get("as_table"):
            rows = [line.split("\t") for line in text.splitlines()]
            data = build_table_html(rows, style, header_rows=int(style.get("header_rows") or 0))
        else:
            data = build_rich_text_html(text, style)
        self._paste(data, "text/html", target)
        return {"ok": True, "target": target.to_dict(), "formatted": "selection",
                "chars": len(text)}

    def replace_selected_image(self, path: str, *, window_id: str = "") -> dict:
        context = self.inspect_selection(window_id=window_id, save_image=False)
        if context["selection"].get("kind") != "image":
            raise RuntimeError("请先在文档中单击选中要替换的图片")
        target = self.target(window_id or str(context["target"].get("window_id") or ""))
        self._focus(target)
        self._key("BackSpace", target=target)
        self._paste(build_image_html(path), "text/html", target)
        return {"ok": True, "target": target.to_dict(), "replaced": "image",
                "path": str(Path(path).expanduser().resolve())}


class ImageEditService:
    """Provider-neutral image edit client used by the office capability."""

    def __init__(self, config_provider: Callable[[], dict], state_dir: str | Path,
                 *, multipart: Callable[..., Any] = post_multipart):
        self.config_provider = config_provider
        self.state_dir = Path(state_dir).expanduser() / "office-edits"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.multipart = multipart

    def _config(self) -> dict:
        root = self.config_provider() or {}
        office = root.get("office") if isinstance(root.get("office"), dict) else {}
        image = office.get("image_edit") if isinstance(office.get("image_edit"), dict) else {}
        vision = root.get("vision") if isinstance(root.get("vision"), dict) else {}
        return {
            "enabled": image.get("enabled", True),
            "command": str(image.get("command") or ""),
            "base_url": str(image.get("base_url") or vision.get("base_url") or root.get("base_url") or ""),
            "api_key": str(image.get("api_key") or vision.get("api_key") or root.get("api_key") or ""),
            "model": str(image.get("model") or "gpt-image-2.5-sunburst"),
            "endpoint": str(image.get("endpoint") or "images/edits"),
            "timeout": int(image.get("timeout") or 240),
        }

    def edit(self, source: str, prompt: str, *, mask: str = "") -> dict:
        source_path = Path(source).expanduser().resolve()
        if not source_path.is_file():
            raise ValueError("选中的图片文件不存在")
        if source_path.stat().st_size > 50 * 1024 * 1024:
            raise ValueError("图片编辑输入不能超过 50 MB")
        if not str(prompt or "").strip():
            raise ValueError("请说明希望怎样修改图片")
        if len(str(prompt)) > 32000:
            raise ValueError("图片编辑说明不能超过 32000 个字符")
        config = self._config()
        if config["enabled"] is False:
            raise RuntimeError("AI 图片编辑已关闭")
        output = self.state_dir / f"edit-{uuid.uuid4().hex}.png"
        if config["command"]:
            values = {"input": str(source_path), "output": str(output), "prompt": str(prompt)}
            command = [part.format(**values) for part in shlex.split(config["command"])]
            completed = subprocess.run(command, capture_output=True, text=True,
                                       timeout=config["timeout"], check=False)
            if completed.returncode != 0 or not output.is_file():
                raise RuntimeError((completed.stderr or "图片编辑命令失败").strip()[:800])
            return {"ok": True, "path": str(output), "provider": "command"}
        if not config["base_url"] or not config["api_key"]:
            raise RuntimeError("请在 office.image_edit 中配置图片编辑 API 或本地 command")
        endpoint = config["endpoint"]
        if not endpoint.startswith(("http://", "https://")):
            endpoint = config["base_url"].rstrip("/") + "/" + endpoint.lstrip("/")
        files = [MultipartFile("image", str(source_path))]
        if mask:
            mask_path = Path(mask).expanduser().resolve()
            if not mask_path.is_file():
                raise ValueError("蒙版文件不存在")
            if mask_path.stat().st_size > 50 * 1024 * 1024:
                raise ValueError("蒙版不能超过 50 MB")
            try:
                from PIL import Image
                with Image.open(source_path) as source_image, Image.open(mask_path) as mask_image:
                    if source_image.size != mask_image.size:
                        raise ValueError("蒙版尺寸必须与原图一致")
                    if "A" not in mask_image.getbands():
                        raise ValueError("蒙版必须包含透明通道")
            except ValueError:
                raise
            except Exception as error:
                raise ValueError("无法验证图片蒙版") from error
            files.append(MultipartFile("mask", str(mask_path)))
        response = self.multipart(
            endpoint,
            {"model": config["model"], "prompt": str(prompt), "n": 1,
             "output_format": "png"},
            files,
            headers={"Authorization": "Bearer " + config["api_key"]},
            timeout=config["timeout"],
        )
        items = response.get("data") if isinstance(response, dict) else None
        item = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}
        if item.get("b64_json"):
            try:
                data = base64.b64decode(str(item["b64_json"]), validate=True)
            except (ValueError, TypeError) as error:
                raise RuntimeError("图片编辑 API 返回了无效图像") from error
        elif item.get("url"):
            url = str(item["url"])
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme not in ("http", "https"):
                raise RuntimeError("图片编辑 API 返回了不安全的下载地址")
            data = request("GET", url, timeout=config["timeout"],
                           max_bytes=32 * 1024 * 1024).body
        else:
            detail = response.get("error") if isinstance(response, dict) else ""
            raise RuntimeError(str(detail or "图片编辑 API 没有返回图片"))
        if len(data) < 8 or len(data) > 32 * 1024 * 1024:
            raise RuntimeError("图片编辑 API 返回的文件大小无效")
        if data.startswith(b"\xff\xd8\xff"):
            output = output.with_suffix(".jpg")
        elif not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise RuntimeError("图片编辑 API 返回了不支持的图像格式")
        output.write_bytes(data)
        os.chmod(output, 0o600)
        return {"ok": True, "path": str(output), "provider": "api",
                "model": config["model"], "bytes": len(data)}
