"""L4 surface: turn a natural-language document edit into a precise plan.

The planner never guesses a location silently.  It must return a contiguous
quote that exists in the current document.  The Office layer then uses the
application's own Find command, verifies the selected quote, and only then
moves the caret or replaces the selection.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable

from ..cognitive.base import ModelRequest

OPERATIONS = ("insert_before", "insert_after", "replace", "append", "insert_at_caret")
SCOPES = ("sentence", "paragraph", "section", "cursor")


def _norm(value: str) -> str:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n+", "\n", text)
    return text.strip()


def _guess_operation(value: str) -> tuple[str, str]:
    text = str(value or "")
    sentence_scope = bool(re.search(r"(这句|那句|这句话|那句话|一句话|句子)", text))
    scope = "sentence" if sentence_scope else "paragraph"
    if re.search(r"(替换|改成|改为|换成|取代)", text):
        return "replace", scope
    if re.search(r"(前面|之前|前边|上方)", text):
        return "insert_before", scope
    if re.search(r"(后面|之后|后边|下方|紧接着)", text):
        return "insert_after", scope
    if re.search(r"(结尾|末尾|最后|文末)", text):
        return "append", "section"
    return "insert_after", scope


def _guess_text(value: str) -> str:
    text = str(value or "")
    quoted = re.findall(r"[“\"「『]([^”\"」』]{1,1000})[”\"」』]", text)
    if quoted:
        return quoted[-1].strip()
    match = re.search(r"[:：]\s*(.+)$", text, flags=re.S)
    if match:
        return match.group(1).strip().strip("。；;")
    return ""


def _guess_target(value: str, document: str, selection: str = "") -> str:
    text = str(value or "")
    quoted = re.findall(r"[“\"「『]([^”\"」』]{2,300})[”\"」』]", text)
    candidates = [item.strip() for item in quoted if item.strip()]
    match = re.search(r"(?:在|于|把|将)\s*(.{2,100}?)(?:的)?(?:这段|那句话|段落)?(?:后面|前面|之后|之前|上面|下面)", text)
    if match:
        candidates.append(match.group(1).strip(" ，。,."))
    if selection.strip():
        candidates.append(selection.strip())
    for candidate in candidates:
        for variant in (candidate, re.sub(r"[节段章部分]+$", "", candidate).strip()):
            if not variant:
                continue
            index = document.find(variant)
            if index >= 0:
                start = document.rfind("\n", 0, index) + 1
                end = document.find("\n", index)
                line = document[start:end if end >= 0 else len(document)].strip()
                return line or variant
    return ""


def _find_quote(document: str, quote: str) -> tuple[str, int, int]:
    """Return the exact document substring and its occurrence count."""
    document = str(document or "")
    wanted = _norm(quote)
    if not wanted:
        return "", 0, 0
    # Fast exact path.
    index = document.find(wanted)
    if index >= 0:
        return wanted, document.count(wanted), index
    # WPS may return CRLF and different spacing through the clipboard.
    pattern = re.escape(wanted).replace(r"\ ", r"\s+").replace(r"\n", r"\s*\n\s*")
    match = re.search(pattern, document, flags=re.S)
    if not match:
        return "", 0, -1
    exact = match.group(0)
    return exact, len(re.findall(pattern, document, flags=re.S)), match.start()


@dataclass
class DocumentCommandService:
    provider_getter: Callable[[], Any]

    def plan(self, instruction: str, *, document: str, selection: str = "",
             visible: str = "", title: str = "") -> dict:
        value = str(instruction or "").strip()
        full_text = str(document or "")
        if not value:
            return {"ok": False, "error": "没有编辑指令"}
        if not full_text.strip():
            return {"ok": False, "error": "读取不到当前文档内容"}
        system = (
            "You are a precise document editing planner. Convert the user's "
            "natural-language edit into JSON only, with these keys: "
            '{"operation":"insert_before|insert_after|replace|append|insert_at_caret",'
            '"target":"exact contiguous quote from the document",'
            '"scope":"sentence|paragraph|section|cursor",'
            '"text":"final plain text to write","confidence":0.0}. '
            "The target MUST be copied verbatim from the document excerpt, never "
            "paraphrased. For a paragraph-level before/after edit target the whole "
            "paragraph. For a request to edit after a section, target the last "
            "paragraph or sentence of that section, not merely its heading. "
            "If the user selected text and refers to 'this', '这段', '这里', use the "
            "selection as target and choose replace or the requested insertion. "
            "If no target can be identified, omit target and set confidence below 0.4. "
            "The text is the final content to insert, not an explanation."
        )
        sections = [f"User instruction:\n{value[:5000]}"]
        if title:
            sections.append("Document title: " + str(title)[:300])
        if selection.strip():
            sections.append("Current selection:\n" + _norm(selection)[:8000])
        if visible.strip():
            sections.append("Visible page excerpt:\n" + _norm(visible)[:12000])
        sections.append("Full document:\n" + full_text[:24000])
        sections.append("Return JSON only.")
        try:
            provider = self.provider_getter()
        except Exception as error:
            return {"ok": False, "error": str(error)}
        if provider is None:
            return {"ok": False, "error": "没有可用的模型供应商"}
        try:
            reply = provider.complete(ModelRequest(
                messages=[{"role": "user", "content": "\n\n".join(sections)}],
                system=system, max_tokens=1200, temperature=0.0,
                options={"surface": "document-command", "thinking": "disabled"}))
        except Exception as error:
            return {"ok": False, "error": str(error)}
        raw = str(getattr(reply, "text", "") or "").strip()
        match = re.search(r"\{[\s\S]*\}", raw)
        try:
            data = json.loads(match.group(0) if match else raw)
        except (ValueError, TypeError):
            return {"ok": False, "error": "模型没有返回有效的编辑计划"}
        operation = str(data.get("operation") or "").strip().lower()
        scope = str(data.get("scope") or "paragraph").strip().lower()
        guessed_operation, guessed_scope = _guess_operation(value)
        if operation not in OPERATIONS:
            operation, scope = guessed_operation, guessed_scope
        if scope not in SCOPES:
            scope = "paragraph"
        text = str(data.get("text") or "").strip()
        target = str(data.get("target") or "").strip()
        if not text and operation != "replace":
            text = _guess_text(value)
        if not text and operation != "replace":
            return {"ok": False, "error": "没有要写入的文字"}
        exact = ""
        occurrences = 0
        index = -1
        if target:
            exact, occurrences, index = _find_quote(full_text, target)
        if not exact:
            fallback = _guess_target(value, full_text, selection)
            if fallback:
                exact, occurrences, index = _find_quote(full_text, fallback)
        if operation in ("insert_before", "insert_after", "replace") and not exact:
            return {"ok": False, "error": "没有定位到目标文字，请选中目标或说得更具体"}
        confidence = 0.0
        try:
            confidence = max(0.0, min(1.0, float(data.get("confidence") or 0)))
        except (TypeError, ValueError):
            confidence = 0.0
        if not confidence:
            confidence = 0.65
        if exact and occurrences <= 1:
            confidence = max(confidence, 0.82)
        elif exact:
            confidence = max(confidence, 0.65)
        before = full_text[max(0, index - 120):index] if index >= 0 else ""
        after = ""
        if index >= 0:
            after = full_text[index + len(exact):index + len(exact) + 160]
        return {
            "ok": True,
            "operation": operation,
            "scope": scope,
            "target": exact,
            "target_quote": exact,
            "occurrences": occurrences,
            "target_index": index,
            "before": before,
            "after": after,
            "text": text,
            "confidence": confidence,
            "engine": str(getattr(provider, "name", "model")),
            "title": str(title or ""),
        }
