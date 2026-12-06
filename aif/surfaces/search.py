"""L4/L3 surface: natural-language desktop search.

The search surface combines three cheap sources:

1. deterministic intent rules (open app / open URL / web search);
2. a local ``fd`` file search with time/type/location hints;
3. an optional concise model answer for question-shaped queries.

Nothing here shells out through ``sh``: ``fd`` is called with an argv array and
results are capped.  The model call is best-effort and never blocks local file
results from being returned.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..cognitive.base import ModelRequest, ProviderError
from ..intent import IntentClassifier
from ..protocol import IntentKind


_EXTENSIONS = {
    "pdf": ["pdf"],
    "图片": ["png", "jpg", "jpeg", "webp", "gif"],
    "照片": ["png", "jpg", "jpeg", "webp", "gif"],
    "截图": ["png", "jpg", "jpeg"],
    "视频": ["mp4", "mkv", "webm", "mov"],
    "音频": ["mp3", "wav", "flac", "m4a", "ogg"],
    "文档": ["pdf", "docx", "pptx", "xlsx", "md", "txt"],
    "代码": ["py", "js", "ts", "qml", "rs", "go", "java", "c", "cpp"],
    "apk": ["apk"],
}

_DIRS = {
    "下载": "Downloads",
    "文档": "Documents",
    "桌面": "Desktop",
    "图片": "Pictures",
    "照片": "Pictures",
    "视频": "Videos",
    "音乐": "Music",
}

_TIME_WINDOWS = [
    (re.compile(r"(刚刚|刚才|today|今天)", re.I), "1d"),
    (re.compile(r"(昨天|yesterday)", re.I), "2d"),
    (re.compile(r"(上周|过去一周|最近一周|this week|last week)", re.I), "7d"),
    (re.compile(r"(上个月|过去一个月|最近一个月|last month)", re.I), "31d"),
    (re.compile(r"(最近|近期|recent)", re.I), "7d"),
]

_STOPWORDS = re.compile(
    r"(帮我|请|找一下|找找|查找|搜索|搜一下|显示|列出|打开|看看|关于|相关|的|文件|找|查|搜|看|要|有|"
    r"\bfind\b|\bsearch\b|\bshow\b|\blist\b|\bopen\b|\bfile\b|\bfiles\b|"
    r"\babout\b|\bplease\b|\bthe\b|\ba\b|\ban\b)", re.I)


@dataclass
class SearchPlan:
    term: str = ""
    extensions: list[str] = field(default_factory=list)
    changed_within: str = ""
    directories: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "term": self.term, "extensions": list(self.extensions),
            "changed_within": self.changed_within,
            "directories": list(self.directories),
        }


def plan_query(query: str, home: str | Path | None = None) -> SearchPlan:
    text = str(query or "").strip()
    home_path = Path(home or Path.home()).expanduser()
    lowered = text.lower()
    extensions: list[str] = []
    for marker, exts in _EXTENSIONS.items():
        if marker in lowered:
            for ext in exts:
                if ext not in extensions:
                    extensions.append(ext)
    directories: list[str] = []
    for marker, folder in _DIRS.items():
        if marker in lowered:
            path = home_path / folder
            if path.is_dir() and str(path) not in directories:
                directories.append(str(path))
    window = ""
    for pattern, value in _TIME_WINDOWS:
        if pattern.search(lowered):
            window = value
            break
    term = _STOPWORDS.sub(" ", text)
    term = re.sub(r"[，。；！？、,.!?;:]+", " ", term)
    term = re.sub(r"\s+", " ", term).strip()
    # Extension markers are filters, not filename terms.
    for marker in list(_EXTENSIONS) + list(_DIRS):
        term = term.replace(marker, " ")
    term = re.sub(r"\s+", " ", term).strip()[:80]
    if len(term) <= 1:
        term = ""
    return SearchPlan(term=term, extensions=extensions, changed_within=window,
                      directories=directories)


@dataclass
class NaturalLanguageSearch:
    provider_getter: Callable[[], Any] | None = None
    config_provider: Callable[[], dict] | None = None
    fd: str = ""
    max_results: int = 10
    command_runner: Callable[..., dict] | None = None

    def _fd(self) -> str:
        return self.fd or shutil.which("fd") or shutil.which("fdfind") or ""

    def _run(self, command: list[str], timeout: int = 8) -> dict:
        if self.command_runner is not None:
            return self.command_runner(command, timeout=timeout)
        try:
            completed = subprocess.run(command, capture_output=True, text=True,
                                       timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as error:
            return {"ok": False, "error": str(error)}
        if completed.returncode not in (0, 1):
            return {"ok": False, "error": (completed.stderr or "").strip()[:500]}
        return {"ok": True, "output": completed.stdout or ""}

    def search_files(self, query: str) -> list[dict]:
        fd = self._fd()
        if not fd:
            return []
        plan = plan_query(query)
        command = [fd, "--color", "never", "--type", "f", "--max-results",
                   str(max(1, min(30, self.max_results)))]
        if plan.changed_within:
            command += ["--changed-within", plan.changed_within]
        for ext in plan.extensions[:4]:
            command += ["--extension", ext]
        term = plan.term.lstrip("-")
        command.append(term if term else ".")
        command.append("--")
        command.extend(plan.directories or [str(Path.home())])
        result = self._run(command)
        if not result.get("ok"):
            return []
        files = []
        for line in str(result.get("output") or "").splitlines():
            path = Path(line.strip()).expanduser()
            if not path.is_file():
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            files.append({
                "path": str(path),
                "name": path.name,
                "size": stat.st_size,
                "modified": stat.st_mtime,
                "kind": "file",
            })
            if len(files) >= self.max_results:
                break
        return files

    def _intent_actions(self, query: str) -> list[dict]:
        intent = IntentClassifier().classify(query)
        slots = intent.slots or {}
        actions: list[dict] = []
        if intent.kind is IntentKind.OPEN_APP and slots.get("name"):
            actions.append({"type": "open_app", "label": "打开应用",
                            "name": str(slots["name"])})
        elif intent.kind is IntentKind.OPEN_URL and slots.get("url"):
            actions.append({"type": "open_url", "label": "打开链接",
                            "url": str(slots["url"])})
        elif intent.kind is IntentKind.SEARCH_WEB and slots.get("query"):
            actions.append({"type": "search_web", "label": "搜索网页",
                            "query": str(slots["query"])})
        elif intent.kind is IntentKind.TRANSLATE:
            actions.append({"type": "ask", "label": "让 Agent 翻译", "query": query})
        return actions

    def _answer(self, query: str, files: list[dict]) -> tuple[str, str]:
        if self.provider_getter is None:
            return "", ""
        provider = None
        try:
            provider = self.provider_getter()
        except Exception:
            return "", ""
        if provider is None:
            return "", ""
        context = ""
        if files:
            context = "\nLocal files:\n" + "\n".join(
                f"- {item['path']}" for item in files[:6])
        system = ("You are the natural-language search layer of a Linux desktop shell. "
                  "Answer in the user's language, concise and concrete (max 3 sentences). "
                  "Use the provided local file list when it is relevant. "
                  "Do not invent files or URLs.")
        try:
            reply = provider.complete(ModelRequest(
                messages=[{"role": "user", "content": f"Query: {query}{context}"}],
                system=system, max_tokens=320, temperature=0.2,
                options={"surface": "nlsearch"}))
        except Exception:
            return "", ""
        return str(getattr(reply, "text", "") or "").strip(), str(
            getattr(provider, "name", "model"))

    def search(self, query: str) -> dict:
        text = str(query or "").strip()
        if not text:
            return {"ok": False, "error": "搜索词不能为空"}
        files = self.search_files(text)
        actions = self._intent_actions(text)
        answer, engine = self._answer(text, files)
        if files and not answer:
            answer = f"找到 {len(files)} 个本地文件。"
        return {
            "ok": True,
            "query": text,
            "answer": answer,
            "engine": engine,
            "files": files,
            "actions": actions,
            "source": "local+model" if answer else "local",
        }
