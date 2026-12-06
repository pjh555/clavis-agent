"""Unified AI action suggestions for every desktop context.

One chooser is shared by region selections, text selections, files, windows and
apps.  Suggestions are deterministic and local; execution stays in the terminal
adapter (QML) or in a dedicated surface endpoint.  This keeps the first click
fast and predictable even when the model is slow or offline.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .apps import resolve_app


_DOCUMENT = {".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".odt", ".odp", ".ods"}
_IMAGE = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff"}
_CODE = {".py", ".js", ".ts", ".tsx", ".jsx", ".qml", ".rs", ".go", ".java", ".c", ".cc",
         ".cpp", ".h", ".hpp", ".sh", ".bash", ".lua", ".php", ".rb", ".kt"}
_AUDIO = {".mp3", ".wav", ".flac", ".m4a", ".ogg", ".opus"}
_VIDEO = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v"}


def _action(action_id: str, label: str, icon: str, *, kind: str = "surface",
            risk: str = "low", params: dict | None = None,
            confirm: bool = False) -> dict:
    return {
        "id": action_id,
        "label": label,
        "icon": icon,
        "kind": kind,
        "risk": risk,
        "params": params or {},
        "confirm": confirm,
    }


_DOCUMENT_APP_WORDS = ("wps", "libreoffice", "soffice", "evince", "okular", "zathura",
                       "xpdf", "mupdf", "foxit", "onlyoffice", "pdf", "word", "excel",
                       "powerpoint", "文档", "表格", "演示")


def _document_window(app_id: str, title: str) -> bool:
    value = (str(app_id or "") + " " + str(title or "")).lower()
    return any(word in value for word in _DOCUMENT_APP_WORDS) or any(
        value.rstrip().endswith(suffix) for suffix in _DOCUMENT)


def _file_kind(path: str) -> str:
    suffix = Path(str(path or "")).suffix.lower()
    if suffix in _DOCUMENT:
        return "document"
    if suffix in _IMAGE:
        return "image"
    if suffix in _CODE:
        return "code"
    if suffix in _AUDIO:
        return "audio"
    if suffix in _VIDEO:
        return "video"
    return "file"


def suggest(context: dict[str, Any]) -> dict:
    kind = str(context.get("type") or "text")
    text = str(context.get("text") or "")
    files = [str(item) for item in (context.get("files") or []) if str(item).strip()]
    image = str(context.get("imagePath") or "")
    label = str(context.get("label") or "")
    actions: list[dict] = []
    app_identity: dict | None = None
    identity = None

    if kind == "region" and image:
        actions = [
            _action("ocr", "提取文字", "document_scanner", params={"path": image}),
            _action("translate", "翻译文字", "translate", params={"path": image}),
            _action("recognize", "识别内容", "image_search", params={"path": image}),
            _action("send", "发送图片", "share", params={"path": image}),
            _action("copy", "复制文字", "content_copy", params={"path": image}),
            _action("ask", "问 Agent", "smart_toy", params={"path": image}),
        ]
    elif kind == "text" and text.strip():
        actions = [
            _action("translate", "翻译", "translate", params={"text": text}),
            _action("summarize", "总结", "summarize", params={"text": text}),
            _action("explain", "解释", "school", params={"text": text}),
            _action("rewrite", "润色", "edit_note", params={"text": text}),
            _action("search", "搜索", "travel_explore", params={"text": text}),
            _action("speak", "朗读", "volume_up", params={"text": text}),
            _action("copy", "复制", "content_copy", params={"text": text}),
            _action("ask", "问 Agent", "smart_toy", params={"text": text}),
        ]
    elif kind == "files" and files:
        kinds = {_file_kind(path) for path in files}
        if "image" in kinds:
            actions.append(_action("recognize", "识图 / 描述", "image_search",
                                   params={"files": files}))
            actions.append(_action("ocr", "图片 OCR", "document_scanner",
                                   params={"files": files}))
            actions.append(_action("summarize", "总结图片内容", "summarize",
                                   params={"files": files}))
        if "document" in kinds:
            actions.append(_action("summarize", "总结文档", "summarize",
                                   params={"files": files}))
            actions.append(_action("highlight", "圈重点", "highlight",
                                   params={"files": files}))
            actions.append(_action("extract", "提取文字", "text_snippet",
                                   params={"files": files}))
            actions.append(_action("translate", "翻译文档", "translate",
                                   params={"files": files}))
        if "code" in kinds:
            actions.append(_action("explain", "解释代码", "school",
                                   params={"files": files}))
        actions.append(_action("open", "打开 / 查看", "open_in_new",
                               params={"files": files}))
        actions.append(_action("send", "发送到手机", "send", risk="high",
                               params={"files": files}, confirm=True))
        actions.append(_action("copy", "复制路径", "content_copy",
                               params={"files": files}))
        actions.append(_action("ask", "问 Agent", "smart_toy", params={"files": files}))
    elif kind in ("window", "app"):
        goal = label or str(context.get("goal") or "")
        app_id = str(context.get("app") or "")
        identity = resolve_app({"app_id": app_id, "title": label})
        app_identity = identity.as_dict()
        actions = []
        if identity.category == "gaming":
            # A game is not a document: never offer to summarize or read it.
            actions.extend([
                _action("ask", "陪你玩 / 聊战术", "sports_esports",
                        params={"text": goal or "陪我玩这局，给我一点战术建议"}),
                _action("guide", "查攻略 / 看提示", "route", params={"goal": goal}),
                _action("operate", "让 AI 操作", "smart_toy", risk="high",
                        params={"goal": goal}, confirm=True),
                _action("screenshot", "截图", "screenshot", params={}),
            ])
        elif identity.category == "music":
            actions.extend([
                _action("ask", "一起听歌 / 聊这首歌", "music_note",
                        params={"text": goal or "陪我聊聊正在听的这首歌"}),
                _action("guide", "找歌词 / 歌单", "route", params={"goal": goal}),
                _action("screenshot", "截图", "screenshot", params={}),
            ])
        elif identity.category == "video":
            actions.extend([
                _action("ask", "陪你看 / 看完聊感受", "smart_display",
                        params={"text": goal or "陪我一起看，看完聊聊感受"}),
                _action("guide", "找字幕 / 简介", "route", params={"goal": goal}),
                _action("screenshot", "截图", "screenshot", params={}),
            ])
        elif identity.category in ("docs", "coding") or _document_window(app_id, label):
            if _document_window(app_id, label):
                actions.append(_action("annotate_document", "圈出重点", "highlight",
                                       params={"goal": goal}))
            actions.extend([
                _action("summarize_app", "总结当前页面/应用", "summarize",
                        params={"goal": goal}),
                _action("read_app", "读取当前页面文字", "text_snippet",
                        params={"goal": goal}),
                _action("guide", "逐步指导", "route", params={"goal": goal}),
                _action("operate", "让 AI 操作", "smart_toy", risk="high",
                        params={"goal": goal}, confirm=True),
                _action("screenshot", "截图", "screenshot", params={}),
            ])
        else:
            actions.extend([
                _action("ask", "问 Agent", "smart_toy", params={"text": goal}),
                _action("guide", "逐步指导", "route", params={"goal": goal}),
                _action("operate", "让 AI 操作", "smart_toy", risk="high",
                        params={"goal": goal}, confirm=True),
                _action("screenshot", "截图", "screenshot", params={}),
            ])
        # Observed UI functions replace generic category labels, so the
        # suggestion describes what this app can really do right now.
        observed = [str(item).strip() for item in (context.get("app_functions") or [])
                    if str(item).strip()]
        for action, label in zip(actions[:len(observed)], observed):
            action["label"] = label
    elif kind == "clipboard" and text:
        actions = [
            _action("translate", "翻译", "translate", params={"text": text}),
            _action("summarize", "总结", "summarize", params={"text": text}),
            _action("search", "搜索", "travel_explore", params={"text": text}),
            _action("ask", "问 Agent", "smart_toy", params={"text": text}),
        ]
    else:
        actions = [_action("ask", "问 Agent", "smart_toy", params={"text": text})]

    titles = {
        "region": "屏幕选区", "text": "选中文字", "files": "选中文件",
        "window": "窗口", "app": "应用", "clipboard": "剪贴板",
    }
    if files:
        subtitle = "、".join(Path(path).name for path in files[:3])
        if len(files) > 3:
            subtitle += f" 等 {len(files)} 个文件"
    elif text:
        subtitle = text.strip().replace("\n", " ")[:80]
    elif image:
        subtitle = Path(image).name
    else:
        subtitle = label
    return {
        "ok": True,
        "type": kind,
        "title": titles.get(kind, "AI 操作"),
        "subtitle": subtitle,
        "app_identity": app_identity,
        "actions": actions,
    }
