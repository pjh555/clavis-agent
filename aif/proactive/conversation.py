"""Bounded next-step proposals for the companion, never executable actions."""
from __future__ import annotations

from collections.abc import Mapping

_BY_CONTEXT = {
    "docs": ("summarize", "extract_actions", "open_questions", "compare"),
    "coding": ("debug_plan", "debug_check", "checklist"),
    "messaging": ("draft_reply", "next_step", "checklist"),
    "browsing": ("compare", "summarize", "checklist", "next_step"),
    "video": ("summarize", "reflect", "next_step"),
    "music": ("reflect", "compare", "next_step"),
    "gaming": ("reflect", "checklist", "next_step"),
}
_DEFAULT = ("next_step", "checklist")
_KNOWN = frozenset(option for options in _BY_CONTEXT.values() for option in options)


def candidates(category: str) -> tuple[str, ...]:
    return _BY_CONTEXT.get(category, _DEFAULT)


def choose(category: str, proposal: object = None) -> list[str]:
    available = candidates(category)
    result = project(proposal, available=available)
    if not result:
        return list(available[:3])
    if len(result) < 2:
        result.extend([item for item in available if item not in result][:2 - len(result)])
    return result


def project(proposal: object, *, available: tuple[str, ...] | frozenset[str] = _KNOWN) -> list[str]:
    if not isinstance(proposal, list):
        return []
    result = []
    for item in proposal[:12]:
        if isinstance(item, str) and item in available and item not in result:
            result.append(item)
            if len(result) == 3:
                break
    return result


def from_outcome(outcome: Mapping) -> list[str]:
    return project(outcome.get("choices"))
