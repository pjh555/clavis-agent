"""Multi-provider application identity resolution (desktop + Android).

No single source is reliable: niri gives app_id/title, /proc gives the real
executable, desktop entries give the product name and function, MPRIS gives the
media player, Android gives the foreground package.  This module turns them
into independent *candidates* and fuses agreeing evidence into one identity.

Adding a new source (Flatpak, browser tab, Wayland toplevel, ...) means adding
one provider — the fusion and public contract stay unchanged.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Protocol

from . import apps as _apps


@dataclass
class Candidate:
    name: str
    category: str
    confidence: float
    source: str
    app_id: str = ""
    capabilities: tuple[str, ...] = ()
    verbs: tuple[str, ...] = ()
    companion: str = ""
    description: str = ""
    evidence: list[tuple[str, str]] = field(default_factory=list)

    def key(self) -> tuple[str, str]:
        return (self.name.casefold(), self.category)


class IdentityProvider(Protocol):
    source: str

    def candidates(self, window: dict, installed: list[dict]) -> list[Candidate]: ...


def _curated(haystack: str, app_id: str = "", strong_extra: str = "") -> Candidate | None:
    for key, name, category, pattern, caps, verbs, companion, desc in _apps._COMPILED:
        if pattern.search(haystack):
            strong = bool(pattern.search(app_id) or pattern.search(strong_extra))
            return Candidate(
                name=name, category=category, confidence=0.92 if strong else 0.7,
                source="curated", capabilities=caps, verbs=verbs,
                companion=companion, description=desc,
                evidence=[("curated", name)])
    return None


class WindowProvider:
    source = "window"

    def candidates(self, window, installed):
        app_id = str(window.get("app_id") or window.get("appId") or "")
        title = str(window.get("title") or "")
        result = []
        hit = _curated(f"{app_id} {title}", app_id)
        if hit:
            result.append(hit)
        # A reverse-DNS or desktop id still yields a readable product name.
        name = _apps.clean_app_id(app_id)
        if name and name not in ("当前应用", "当前窗口"):
            result.append(Candidate(name=name, category="other", confidence=0.35,
                                    source="window", app_id=app_id,
                                    evidence=[("window", app_id or title)]))
        return result


class DesktopEntryProvider:
    source = "desktop"

    def candidates(self, window, installed):
        needles = [str(window.get(key) or "") for key in
                   ("app_id", "title", "exe", "comm", "executable")]
        result = []
        for entry in installed or []:
            if not isinstance(entry, dict):
                continue
            meta = _apps._desktop_metadata(entry)
            keys = [str(entry.get("id") or ""), str(entry.get("name") or ""),
                    meta.get("startup_wm_class", ""),
                    str(entry.get("command") or "").split()[-1]]
            if not any(k and len(k) >= 3 and any(k.casefold() in n.casefold() or n.casefold() in k.casefold()
                                                for n in needles if n) for k in keys if k):
                continue
            category, confidence = _apps._category_from_metadata(
                meta, {"exe": "", "argv": ""},
                str(window.get("app_id") or ""), str(window.get("title") or ""))
            result.append(Candidate(
                name=meta.get("name") or str(entry.get("name") or ""),
                category=category or "other", confidence=max(0.55, confidence),
                source="desktop", app_id=str(entry.get("id") or ""),
                description=meta.get("comment") or meta.get("generic") or "",
                evidence=[("desktop", str(entry.get("id") or ""))]))
        return result[:3]


class ProcessProvider:
    source = "process"

    def candidates(self, window, installed):
        process = _apps._process_evidence(int(window.get("pid") or 0))
        if not process:
            return []
        text = " ".join(str(process.get(key) or "") for key in ("exe", "argv", "comm", "parent"))
        hit = _curated(text, strong_extra=process.get("exe") or "")
        if hit:
            hit.source = "process"
            hit.evidence = [("process", process.get("exe") or process.get("comm") or "")]
            return [hit]
        name = _apps.clean_app_id(process.get("exe") or "")
        return [Candidate(name=name, category="other", confidence=0.4,
                          source="process", capabilities=("ask",),
                          evidence=[("process", process.get("exe") or "")])] if name else []


class AndroidProvider:
    source = "android"

    def candidates(self, window, installed):
        package = str(window.get("android_package") or "")
        activity = str(window.get("android_activity") or "")
        if not package:
            return []
        hit = _curated(f"{package} {activity}", package)
        if hit:
            hit.source = "android"
            hit.evidence = [("android", package)]
            hit.app_id = package
            hit.confidence = max(hit.confidence, 0.9)
        else:
            hit = Candidate(name=_apps.clean_app_id(package), category="other",
                            confidence=0.6, source="android", app_id=package,
                            evidence=[("android", package)])
        return [hit]


class MprisProvider:
    source = "mpris"

    def candidates(self, window, installed):
        players = window.get("mpris") or []
        result = []
        for player in players[:3]:
            identity = str(player.get("identity") or player.get("name") or "") if isinstance(player, dict) else str(player)
            if not identity:
                continue
            hit = _curated(identity)
            if hit:
                hit.source = "mpris"
                hit.evidence = [("mpris", identity)]
                result.append(hit)
        return result


class TitleProvider:
    source = "title"

    def candidates(self, window, installed):
        title = str(window.get("title") or "")
        for category, pattern in _apps._TITLE_HINTS:
            if pattern.search(title):
                return [Candidate(name=_apps.clean_app_id(str(window.get("app_id") or "")) or "当前窗口",
                                  category=category, confidence=0.5, source="title",
                                  evidence=[("title", title[:60])])]
        return []


_DEFAULT_PROVIDERS = (
    WindowProvider(), AndroidProvider(), MprisProvider(),
    DesktopEntryProvider(), ProcessProvider(), TitleProvider(),
)


def resolve_identity(window: dict | None, installed: Iterable[dict] | None = None,
                     *, providers: tuple[IdentityProvider, ...] = _DEFAULT_PROVIDERS) -> _apps.AppIdentity:
    window = window if isinstance(window, dict) else {}
    installed = list(installed or [])
    candidates: list[Candidate] = []
    for provider in providers:
        try:
            candidates.extend(provider.candidates(window, installed))
        except Exception:
            continue
    if not candidates:
        candidates = [Candidate(name="当前应用", category="other", confidence=0.0,
                                source="window", evidence=[])]

    groups: dict[tuple[str, str], list[Candidate]] = {}
    for candidate in candidates:
        if candidate.category == "other" and any(c.category != "other" for c in candidates):
            continue
        groups.setdefault(candidate.key(), []).append(candidate)
    ranked = sorted(groups.values(), key=lambda group: (
        max(item.confidence for item in group) + 0.08 * (len({item.source for item in group}) - 1)),
        reverse=True)
    best = ranked[0]
    winner = max(best, key=lambda item: item.confidence)
    generic = {"浏览器", "游戏", "音乐", "视频", "聊天", "代码编辑器", "终端", "文档"}
    display_name = winner.name
    raw_id = str(window.get("app_id") or window.get("appId") or "")
    if display_name in generic and raw_id:
        display_name = _apps.clean_app_id(raw_id) or display_name
    merged: list[tuple[str, str]] = []
    for item in best:
        for evidence in item.evidence:
            if evidence not in merged:
                merged.append(evidence)
    confidence = min(0.99, max(item.confidence for item in best)
                     + 0.06 * (len({item.source for item in best}) - 1))
    return _apps.AppIdentity(
        key=winner.app_id or _apps._norm(winner.name) or "window",
        name=display_name, category=winner.category,
        capabilities=winner.capabilities or _apps._CATEGORY_CAPABILITIES.get(winner.category, ("ask",)),
        verbs=winner.verbs, companion=winner.companion
        or _apps._CATEGORY_COMPANION.get(winner.category, "general"),
        description=winner.description or _apps._CATEGORY_DESCRIPTION.get(winner.category, "普通应用"),
        confidence=confidence, source=winner.source,
        app_id=str(window.get("app_id") or winner.app_id or ""),
        title=str(window.get("title") or ""), evidence=tuple(merged[:8]))
