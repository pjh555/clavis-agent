"""Bounded conversation context with token budget and structured compaction.

The model provider receives a bounded view of the transcript.  When the
transcript exceeds the budget, older messages are replaced by a structured
summary that keeps the active goal, checklist, open questions, evidence ids
and recent failures.  A caller can inject a model summarizer; the deterministic
fallback always works offline.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from .long_task import trim_wire, wire_chars

SummaryHook = Callable[[list[dict], dict[str, Any]], None]
Summarizer = Callable[[list[dict], dict[str, Any]], str]


def estimate_tokens(value: Any) -> int:
    """Cheap provider-agnostic token estimate.

    Latin text is roughly four characters per token.  CJK and other
    non-ASCII characters are counted as one token per character, which is
    deliberately conservative.
    """
    text = value if isinstance(value, str) else json.dumps(
        value, ensure_ascii=False, default=str)
    if not text:
        return 0
    wide = sum(1 for char in text if ord(char) > 127)
    return max(1, int(wide + (len(text) - wide) / 4.0) + 1)


@dataclass(frozen=True)
class ContextBudget:
    max_chars: int = 60_000
    max_tokens: int = 0
    keep_recent: int = 8
    summary_chars: int = 1_200
    summary_tokens: int = 0

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> "ContextBudget":
        value = config.get("context") if isinstance(config, Mapping) else {}
        if not isinstance(value, Mapping):
            value = {}
        max_tokens = max(0, int(value.get("max_tokens") or 0))
        max_chars = max(2_000, int(value.get("max_chars") or 60_000))
        if max_tokens and not value.get("max_chars"):
            max_chars = max(2_000, max_tokens * 4)
        return cls(
            max_chars=max_chars,
            max_tokens=max_tokens,
            keep_recent=max(2, min(40, int(value.get("keep_recent") or 8))),
            summary_chars=max(200, min(8_000, int(value.get("summary_chars") or 1_200))),
            summary_tokens=max(0, int(value.get("summary_tokens") or 0)),
        )

    def _char_limit(self) -> int:
        if self.max_tokens <= 0:
            return self.max_chars
        return min(self.max_chars, max(2_000, self.max_tokens * 4))

    def _summary_limit(self) -> int:
        if self.summary_tokens <= 0:
            return self.summary_chars
        return min(self.summary_chars, max(200, self.summary_tokens * 4))

    def fit(self, messages: list[dict], *,
            state: Mapping[str, Any] | None = None,
            summarizer: Summarizer | None = None,
            hooks: Mapping[str, list[SummaryHook]] | None = None
            ) -> tuple[list[dict], dict]:
        items = [dict(item) for item in messages if isinstance(item, dict)]
        if not items:
            return [], {"compacted": False, "kept": 0, "summarized": 0,
                        "tokens": 0}
        limit = self._char_limit()
        total = sum(_chars(item) for item in items)
        total_tokens = sum(estimate_tokens(item) for item in items)
        if total <= limit and len(items) <= self.keep_recent * 2:
            return items, {"compacted": False, "kept": len(items),
                           "summarized": 0, "chars": total,
                           "tokens": total_tokens}
        keep = min(len(items), self.keep_recent)
        older = items[:-keep] if keep else []
        recent = items[-keep:] if keep else items
        context = _context_state(state, older)
        _run_hooks(hooks, "pre_compact", items, context)
        summary = ""
        if summarizer is not None and older:
            try:
                summary = str(summarizer(older, context) or "").strip()
            except Exception:
                summary = ""
        if not summary:
            summary = _summarize(older, self._summary_limit(), context)
        fitted = ([{"role": "assistant", "content": summary}] if summary else []) + recent
        while len(fitted) > 1 and sum(_chars(item) for item in fitted) > limit:
            if summary:
                excess = sum(_chars(item) for item in fitted) - limit
                keep = max(80, len(summary) - excess - 32)
                if keep < len(summary):
                    summary = summary[:keep].rstrip()
                    fitted[0]["content"] = summary
                    continue
                fitted.pop(0)
                summary = ""
            else:
                fitted.pop(0)
        # A single huge recent message still needs a hard bound.
        if fitted and sum(_chars(item) for item in fitted) > limit:
            fitted[-1] = _compact_message(fitted[-1], max(256, limit // 2))
        info = {"compacted": True, "kept": len(recent),
                "summarized": len(older), "chars": sum(_chars(item) for item in fitted),
                "tokens": sum(estimate_tokens(item) for item in fitted),
                "structured": True,
                "evidence_ids": list(context.get("evidence_ids") or [])}
        _run_hooks(hooks, "post_compact", fitted, info)
        return fitted, info

    def fit_wire(self, messages: list[dict], *,
                 state: Mapping[str, Any] | None = None,
                 summarizer: Summarizer | None = None,
                 hooks: Mapping[str, list[SummaryHook]] | None = None
                 ) -> tuple[list[dict], dict]:
        """Trim a live tool-call wire without breaking tool result pairing."""
        items = [dict(item) for item in messages if isinstance(item, dict)]
        context = _context_state(state, items)
        _run_hooks(hooks, "pre_compact", items, context)
        fitted = trim_wire(
            items,
            max_messages=max(24, self.keep_recent * 4),
            max_chars=self._char_limit(),
            allow_pending=False,
        )
        info = {
            "compacted": fitted != items,
            "kept": len(fitted),
            "dropped": max(0, len(items) - len(fitted)),
            "chars": wire_chars(fitted),
            "tokens": sum(estimate_tokens(item) for item in fitted),
        }
        _run_hooks(hooks, "post_compact", fitted, info)
        return fitted, info


def _chars(message: Mapping[str, Any]) -> int:
    content = message.get("content")
    if isinstance(content, str):
        return len(content)
    try:
        return len(json.dumps(content, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return len(str(content))


def _context_state(state: Mapping[str, Any] | None,
                   messages: list[dict]) -> dict[str, Any]:
    value = dict(state or {})
    evidence: list[str] = []
    failures: list[str] = []
    for message in messages:
        text = str(message.get("content") or "")
        role = str(message.get("role") or "")
        if role == "tool":
            try:
                payload = json.loads(text)
            except (ValueError, TypeError):
                payload = {}
            if isinstance(payload, dict):
                for key in ("evidence_ids", "evidence_id", "source_id"):
                    raw = payload.get(key)
                    if isinstance(raw, str):
                        evidence.append(raw)
                    elif isinstance(raw, (list, tuple)):
                        evidence.extend(str(item) for item in raw)
            if '"ok":false' in text.replace(" ", "").casefold():
                failures.append(text[:240])
        if any(token in text.casefold() for token in
               ("error", "failed", "失败", "超时", "timeout")):
            failures.append(text[:240])
    if evidence:
        value.setdefault("evidence_ids", list(dict.fromkeys(evidence)))
    if failures:
        value.setdefault("failures", list(dict.fromkeys(failures))[:8])
    return value


def _summarize(messages: list[dict], limit: int,
               state: Mapping[str, Any] | None = None) -> str:
    state = state if isinstance(state, Mapping) else {}
    lines = ["Earlier conversation summary:"]
    goal = str(state.get("goal") or "").strip()
    if goal:
        lines.append(f"Goal: {goal[:1200]}")
    checklist = state.get("checklist") or state.get("items")
    if isinstance(checklist, list) and checklist:
        rendered = []
        for item in checklist[:12]:
            if isinstance(item, Mapping):
                rendered.append(
                    f"[{item.get('status') or 'pending'}] {item.get('goal') or item}")
            else:
                rendered.append(str(item))
        lines.append("Checklist: " + " | ".join(rendered))
    unresolved = state.get("unresolved") or state.get("open_questions")
    if isinstance(unresolved, list) and unresolved:
        lines.append("Unresolved: " + " | ".join(
            str(item)[:240] for item in unresolved[:8]))
    evidence = state.get("evidence_ids")
    if isinstance(evidence, list) and evidence:
        lines.append("Evidence ids: " + ", ".join(
            str(item) for item in evidence[:24]))
    failures = state.get("failures")
    if isinstance(failures, list) and failures:
        lines.append("Recent failures: " + " | ".join(
            str(item)[:240] for item in failures[:6]))
    for message in messages:
        role = str(message.get("role") or "message")
        content = message.get("content")
        if isinstance(content, list):
            content = " ".join(str(item.get("text") or "") for item in content
                               if isinstance(item, dict))
        text = " ".join(str(content or "").split())
        if text:
            lines.append(f"{role}: {text[:240]}")
    return "\n".join(lines)[:limit].rstrip()


def _run_hooks(hooks: Mapping[str, list[SummaryHook]] | None,
               name: str, messages: list[dict],
               info: dict[str, Any]) -> None:
    if not hooks:
        return
    for hook in hooks.get(name) or ():
        try:
            hook(messages, info)
        except Exception:
            continue


def _compact_message(message: dict, limit: int) -> dict:
    compact = dict(message)
    content = compact.get("content")
    if isinstance(content, str) and len(content) > limit:
        compact["content"] = content[:limit] + "\n[context truncated]"
    return compact


@dataclass
class TokenBudget:
    """Optional per-turn token guard shared by agent and synthesis calls."""
    max_input_tokens: int = 0
    max_output_tokens: int = 0
    max_total_tokens: int = 0
    used_input_tokens: int = 0
    used_output_tokens: int = 0

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> "TokenBudget":
        value = config.get("context") if isinstance(config, Mapping) else {}
        value = value if isinstance(value, Mapping) else {}
        budget = config.get("budget") if isinstance(config, Mapping) else {}
        budget = budget if isinstance(budget, Mapping) else {}
        return cls(
            max_input_tokens=max(0, int(
                value.get("max_input_tokens") or budget.get("max_input_tokens") or 0)),
            max_output_tokens=max(0, int(
                value.get("max_output_tokens") or budget.get("max_output_tokens") or 0)),
            max_total_tokens=max(0, int(
                value.get("max_total_tokens") or budget.get("max_total_tokens") or 0)),
        )

    def estimate_request(self, messages: list[dict], system: str = "",
                         tools: list[dict] | None = None) -> int:
        total = estimate_tokens(system)
        total += sum(estimate_tokens(item) for item in messages)
        if tools:
            total += estimate_tokens(tools)
        return total

    def admit(self, estimated_input: int, requested_output: int = 0) -> tuple[bool, str]:
        if self.max_input_tokens and estimated_input > self.max_input_tokens:
            return False, (f"input tokens {estimated_input} > "
                           f"{self.max_input_tokens}")
        if self.max_total_tokens:
            projected = (self.used_input_tokens + estimated_input +
                         self.used_output_tokens + requested_output)
            if projected > self.max_total_tokens:
                return False, (f"projected tokens {projected} > "
                               f"{self.max_total_tokens}")
        return True, ""

    def record(self, usage: Mapping[str, Any] | None,
               estimated_input: int = 0) -> None:
        usage = usage if isinstance(usage, Mapping) else {}
        prompt = int(usage.get("prompt_tokens") or usage.get("input_tokens") or
                     usage.get("input_token_count") or 0)
        completion = int(usage.get("completion_tokens") or
                         usage.get("output_tokens") or
                         usage.get("output_token_count") or 0)
        self.used_input_tokens += prompt or max(0, int(estimated_input))
        self.used_output_tokens += completion

    def snapshot(self) -> dict[str, Any]:
        return {"max_input_tokens": self.max_input_tokens,
                "max_output_tokens": self.max_output_tokens,
                "max_total_tokens": self.max_total_tokens,
                "used_input_tokens": self.used_input_tokens,
                "used_output_tokens": self.used_output_tokens}

    def remaining_output(self, requested: int) -> int:
        value = max(1, int(requested or 0))
        if self.max_output_tokens:
            value = min(value, self.max_output_tokens)
        if self.max_total_tokens:
            remaining = (self.max_total_tokens - self.used_input_tokens -
                         self.used_output_tokens)
            value = min(value, max(1, remaining))
        return value
