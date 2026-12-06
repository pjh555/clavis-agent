"""Bounded claim audit for final answers.

This is not a proof system.  It catches the most common unsupported claims:
numbers that never appeared in tool evidence and URLs that were not cited.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

_NUMBER = re.compile(r"(?<![A-Za-z0-9_.])[-+]?\d+(?:\.\d+)?%?(?![A-Za-z0-9_])")
_URL = re.compile(r"https?://[^\s)\]}>，。；;]+", re.I)
_QUOTED = re.compile(r"[“\"「](.{6,120}?)[”\"」]")
_DATE = re.compile(r"\b20\d{2}[-/年]\d{1,2}(?:[-/月]\d{1,2}日?)?\b")
_VERSION = re.compile(r"\bv?\d+\.\d+(?:\.\d+){0,3}\b")


@dataclass(frozen=True)
class ClaimAudit:
    supported_numbers: int = 0
    unsupported_numbers: tuple[str, ...] = ()
    unsupported_urls: tuple[str, ...] = ()
    unsupported_quotes: tuple[str, ...] = ()
    unsupported_dates: tuple[str, ...] = ()
    unsupported_versions: tuple[str, ...] = ()
    evidence_chars: int = 0

    @property
    def ok(self) -> bool:
        return not any((self.unsupported_numbers, self.unsupported_urls,
                        self.unsupported_quotes, self.unsupported_dates,
                        self.unsupported_versions))

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok,
                "supported_numbers": self.supported_numbers,
                "unsupported_numbers": list(self.unsupported_numbers),
                "unsupported_urls": list(self.unsupported_urls),
                "unsupported_quotes": list(self.unsupported_quotes),
                "unsupported_dates": list(self.unsupported_dates),
                "unsupported_versions": list(self.unsupported_versions),
                "evidence_chars": self.evidence_chars}


def audit_claims(text: str, evidence: Any = None,
                 citations: Iterable[Mapping[str, Any]] = ()) -> ClaimAudit:
    answer = str(text or "")
    evidence_text = _evidence_text(evidence)
    cited_urls = {str(item.get("url") or "").rstrip("/")
                  for item in citations or () if isinstance(item, Mapping)}
    numbers = []
    supported = 0
    for match in _NUMBER.finditer(answer):
        token = match.group(0)
        numbers.append(token)
        if token in evidence_text or token.rstrip("%") in evidence_text:
            supported += 1
    unsupported_numbers = tuple(dict.fromkeys(
        token for token in numbers
        if token not in evidence_text and token.rstrip("%") not in evidence_text))
    unsupported_urls = tuple(dict.fromkeys(
        url.rstrip("/") for url in _URL.findall(answer)
        if url.rstrip("/") not in cited_urls
        and url.rstrip("/") not in evidence_text))
    unsupported_quotes = tuple(dict.fromkeys(
        text for text in _QUOTED.findall(answer)
        if text not in evidence_text))
    unsupported_dates = tuple(dict.fromkeys(
        value for value in _DATE.findall(answer)
        if value not in evidence_text))
    unsupported_versions = tuple(dict.fromkeys(
        value for value in _VERSION.findall(answer)
        if value not in evidence_text and value.lstrip("v") not in evidence_text))
    return ClaimAudit(supported, unsupported_numbers, unsupported_urls,
                      unsupported_quotes, unsupported_dates,
                      unsupported_versions, len(evidence_text))


def _evidence_text(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, default=str)[:200_000]
    except (TypeError, ValueError):
        return str(value)[:200_000]
