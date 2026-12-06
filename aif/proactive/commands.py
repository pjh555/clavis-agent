"""Evidence-bound suggestions. UI labels and model output are never executable."""
from __future__ import annotations

from collections import deque
import hashlib
import hmac
import json
import re
import secrets
import threading
import time

MAX_SELECTION = 8000
ACTION_TTL = 60
TEXT_GOALS = {
    "summarize_selection": "Summarize the main points in the selected text. Preserve names and numbers.",
    "extract_selection_tasks": "Extract only explicit action items. Include an owner or deadline only if stated.",
    "explain_selection_error": "Explain the selected error. Separate observed facts from likely causes and suggest a safe check.",
    "explain_selection_code": "Explain the behavior of the selected code. Identify assumptions and unclear parts without changing anything.",
    "find_selection_questions": "List the most important open questions or ambiguities in the selected text.",
}

SELECTION_CONTEXT = {
    "explain_selection_error": "selection_error",
    "explain_selection_code": "selection_code",
    "extract_selection_tasks": "selection_tasks",
    "summarize_selection": "selection_text",
}


def command_context(commands, app):
    """Describe what was observed, not what the user supposedly intended."""
    if not commands:
        return {"kind": "none"}
    first = commands[0]
    if first["label"] == "focus_previous" and app and first["name"] != app:
        return {"kind": "window_handoff", "app": app, "previous": first["name"]}
    if first["label"] == "focus_previous":
        return {"kind": "window_switch"}
    return {"kind": SELECTION_CONTEXT.get(first["label"], "selection_text")}


def _number(value):
    return value if type(value) is int and value > 0 else 0


def window_binding(window):
    if not isinstance(window, dict):
        return {}
    app = window.get("app_id") or window.get("appId")
    window_id, pid = _number(window.get("id")), _number(window.get("pid"))
    if window_id and pid and isinstance(app, str) and 0 < len(app) <= 256:
        return {"id": window_id, "pid": pid, "app_id": app}
    return {}


def public_commands(outcome):
    return [{"id": item["id"], "label": item["label"], "target": item["name"]}
            for item in (outcome.get("commands") or [])
            if isinstance(item, dict) and all(isinstance(item.get(key), str)
                                              for key in ("id", "label", "name"))][:3]


class CompanionCommands:
    def __init__(self, clock=time.time):
        self.epoch = secrets.token_hex(16)
        self._clock = clock
        self._key = secrets.token_bytes(32)
        self._windows = deque(maxlen=6)
        self._lock = threading.Lock()

    def _sign(self, record):
        payload = json.dumps(record, sort_keys=True, ensure_ascii=False)
        return {**record, "signature": hmac.new(self._key, payload.encode(), hashlib.sha256).hexdigest()}

    def _issue(self, record):
        return self._sign({**record, "epoch": self.epoch, "expires_at": self._clock() + ACTION_TTL})

    def valid(self, record):
        if (not isinstance(record, dict) or record.get("epoch") != self.epoch
                or type(record.get("expires_at")) not in (int, float)
                or not record["expires_at"] > self._clock()):
            return False
        signature = record.get("signature")
        if not isinstance(signature, str) or len(signature) != 64 or not signature.isascii():
            return False
        expected = self._sign({key: value for key, value in record.items() if key != "signature"})
        return hmac.compare_digest(expected["signature"], signature)

    def observe_window(self, current, name, windows):
        source = window_binding(current)
        if not source:
            return []
        live = {bound["id"]: bound for item in windows if (bound := window_binding(item))}
        if live.get(source["id"]) != source:
            return []
        with self._lock:
            previous = [(target, label) for target, label in self._windows
                        if target != source and live.get(target["id"]) == target]
            self._windows.clear()
            self._windows.extend([(source, name), *previous])
        distinct = {}
        for target, label in previous:
            if label and label not in distinct:
                distinct[label] = target
        return [self._issue({"id": f"focus:{target['id']}",
                 "label": "focus_previous" if index == 0 else "focus_recent",
                 "name": label, "source": source, "target": target})
                for index, (label, target) in enumerate(list(distinct.items())[:2])]

    def selection_mark(self, window, text):
        source = window_binding(window)
        value = text.strip() if isinstance(text, str) else ""
        if not source or not 12 <= len(value) <= MAX_SELECTION:
            return ""
        # Treat likely credentials as unavailable, even if selected.
        if re.search(r"(?i)-----begin .*private key-----|\b(?:password|secret|api[_-]?key|token)\s*[:=]|\bsk-[\w-]{12,}", value):
            return ""
        payload = json.dumps([source, str(window.get("title") or ""), value], ensure_ascii=False)
        return hmac.new(self._key, payload.encode(), hashlib.sha256).hexdigest()

    def observe_selection(self, window, text, category):
        mark = self.selection_mark(window, text)
        if not mark:
            return []
        base = ["summarize_selection", "extract_selection_tasks", "find_selection_questions"]
        if re.search(r"\b(?:traceback|failed)\b|\b\w*(?:error|exception)\s*:|报错|异常", text, re.I):
            base = ["explain_selection_error", "summarize_selection", "find_selection_questions"]
        elif category == "coding" and re.search(r"[{};()]|\b(?:def|import|class|function)\s", text):
            base = ["explain_selection_code", "summarize_selection", "find_selection_questions"]
        elif re.search(r"(?im)^\s*(?:[-*]\s*\[ \]|(?:action items?|to-?do|next steps?|待办|下一步)\s*[:：])", text):
            base = ["extract_selection_tasks", "summarize_selection", "find_selection_questions"]
        return [self._issue({"id": kind, "label": kind, "name": "", "source": window_binding(window),
                             "mark": mark}) for kind in base]
