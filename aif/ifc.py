"""A small information-flow label lattice for tool inputs and outputs.

This is a typed policy layer, not a complete dynamic IFC system.  It models
integrity and confidentiality labels, joins labels from external sources, and
checks mutating sinks against a configured policy.  Approvals declassify the
specific argument payload for one call.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Iterable, Mapping

from .taint import SIDE_EFFECTS, UNTRUSTED_SOURCES, _fragments


class Integrity(IntEnum):
    UNTRUSTED = 1
    TRUSTED = 2


class Confidentiality(IntEnum):
    PUBLIC = 0
    PRIVATE = 1
    SECRET = 2


@dataclass(frozen=True)
class FlowLabel:
    integrity: Integrity = Integrity.TRUSTED
    confidentiality: Confidentiality = Confidentiality.PUBLIC
    sources: frozenset[str] = frozenset()

    @classmethod
    def untrusted(cls, source: str = "") -> "FlowLabel":
        return cls(Integrity.UNTRUSTED, Confidentiality.PUBLIC,
                   frozenset({source}) if source else frozenset())

    def join(self, other: "FlowLabel") -> "FlowLabel":
        return FlowLabel(
            Integrity(min(int(self.integrity), int(other.integrity))),
            Confidentiality(max(int(self.confidentiality),
                                int(other.confidentiality))),
            self.sources | other.sources)

    def as_dict(self) -> dict[str, Any]:
        return {"integrity": self.integrity.name,
                "confidentiality": self.confidentiality.name,
                "sources": sorted(self.sources)}

    def _trace(self, kind: str, capability: str, label: FlowLabel, **extra) -> None:
        self.trace.append({"kind": kind, "capability": str(capability),
                           "integrity": label.integrity.name,
                           "sources": sorted(label.sources), **extra})
        if len(self.trace) > 200:
            del self.trace[:100]

    @classmethod
    def from_dict(cls, value: Mapping[str, Any] | None) -> "FlowLabel":
        value = value if isinstance(value, Mapping) else {}
        try:
            integrity = Integrity[str(value.get("integrity") or "TRUSTED")]
        except KeyError:
            integrity = Integrity.TRUSTED
        try:
            confidentiality = Confidentiality[
                str(value.get("confidentiality") or "PUBLIC")]
        except KeyError:
            confidentiality = Confidentiality.PUBLIC
        return cls(integrity, confidentiality,
                   frozenset(str(item) for item in value.get("sources") or ()))


@dataclass(frozen=True)
class FlowSink:
    required_integrity: Integrity = Integrity.TRUSTED
    on_violation: str = "approval"  # approval | deny


@dataclass(frozen=True)
class FlowDecision:
    allowed: bool
    requires_confirmation: bool = False
    reason: str = ""
    label: FlowLabel = FlowLabel()
    matched: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"allowed": self.allowed,
                "requires_confirmation": self.requires_confirmation,
                "reason": self.reason, "label": self.label.as_dict(),
                "matched": self.matched}


class FlowPolicy:
    def __init__(self, sinks: Mapping[str, FlowSink] | None = None,
                 default: FlowSink | None = None):
        self.sinks = dict(sinks or {})
        self.default = default or FlowSink()

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> "FlowPolicy":
        security = (config or {}).get("security") if isinstance(config, Mapping) else {}
        security = security if isinstance(security, Mapping) else {}
        value = security.get("ifc") if isinstance(security.get("ifc"), Mapping) else {}
        sinks = {}
        raw = value.get("sinks") if isinstance(value.get("sinks"), Mapping) else {}
        for name, item in raw.items():
            item = item if isinstance(item, Mapping) else {}
            mode = str(item.get("on_violation") or "approval").lower()
            sinks[str(name)] = FlowSink(
                Integrity.TRUSTED,
                mode if mode in ("approval", "deny") else "approval")
        mode = str(value.get("mode") or "approval").lower()
        default = FlowSink(
            Integrity.TRUSTED,
            mode if mode in ("approval", "deny") else "approval")
        for name in SIDE_EFFECTS:
            sinks.setdefault(name, default)
        return cls(sinks, default)

    def sink(self, capability: str) -> FlowSink | None:
        return self.sinks.get(str(capability))


@dataclass
class FlowTracker:
    policy: FlowPolicy = field(default_factory=FlowPolicy)
    label: FlowLabel = field(default_factory=FlowLabel)
    model_label: FlowLabel = field(default_factory=FlowLabel)
    implicit: bool = False
    fragments: set[str] = field(default_factory=set)
    fragment_labels: dict[str, FlowLabel] = field(default_factory=dict)
    declassified: set[str] = field(default_factory=set)
    trace: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> "FlowTracker":
        return cls(policy=FlowPolicy.from_config(config))

    def observe(self, capability: str, result: Any = None) -> FlowLabel:
        if str(capability) not in UNTRUSTED_SOURCES:
            return self.label
        label = self.label.join(FlowLabel.untrusted(str(capability)))
        self.label = label
        output = getattr(result, "output", result)
        for fragment in _fragments(output)[:240]:
            self.fragments.add(fragment)
            self.fragment_labels[fragment] = label
        self._trace("source", capability, label)
        return self.label

    def observe_model(self, text: str = "") -> FlowLabel:
        """Conservatively propagate the context label through model output."""
        self.model_label = self.model_label.join(self.label)
        if self.label.integrity < Integrity.TRUSTED:
            self.implicit = True
        for fragment in _fragments(str(text or ""))[:240]:
            self.fragments.add(fragment)
            self.fragment_labels.setdefault(fragment, self.model_label)
        self._trace("model", "output", self.model_label)
        return self.model_label

    def _effective_label(self) -> FlowLabel:
        return self.label.join(self.model_label)

    def check(self, capability: str, arguments: Mapping[str, Any] | None = None
              ) -> FlowDecision:
        sink = self.policy.sink(capability)
        if sink is None:
            return FlowDecision(True, label=self.label)
        arguments = arguments if isinstance(arguments, Mapping) else {}
        digest = _digest(arguments)
        matched = self._match(arguments)
        required = sink.required_integrity
        matched_label = (self.fragment_labels.get(matched)
                         if matched else None)
        effective = self._effective_label().join(
            matched_label) if matched_label else self._effective_label()
        if effective.integrity >= required and not matched:
            return FlowDecision(True, label=effective)
        if digest in self.declassified:
            return FlowDecision(True, label=self.label,
                                reason="参数已由用户批准解分类")
        reason = (
            f"信息流策略拒绝 {capability}：来源={sorted(effective.sources)}，"
            f"需要 integrity={required.name}")
        decision = (FlowDecision(False, False, reason, effective, matched)
                    if sink.on_violation == "deny" else
                    FlowDecision(True, True, reason, effective, matched))
        self._trace("sink", capability,
                    effective, allowed=decision.allowed,
                    confirmation=decision.requires_confirmation,
                    matched=matched)
        return decision

    def declassify(self, capability: str,
                   arguments: Mapping[str, Any] | None = None) -> None:
        self.declassified.add(_digest(arguments or {}))

    def _match(self, arguments: Mapping[str, Any]) -> str:
        for value in _strings(arguments):
            for fragment in self.fragments:
                if len(fragment) >= 8 and fragment in value:
                    return fragment
        return ""

    def as_dict(self) -> dict[str, Any]:
        return {"label": self.label.as_dict(),
                "model_label": self.model_label.as_dict(),
                "implicit": self.implicit,
                "fragments": len(self.fragments),
                "declassified": len(self.declassified),
                "trace_count": len(self.trace),
                "trace": list(self.trace[-10:])}

    def _trace(self, kind: str, capability: str, label: FlowLabel, **extra) -> None:
        self.trace.append({"kind": kind, "capability": str(capability),
                           "integrity": label.integrity.name,
                           "sources": sorted(label.sources), **extra})
        if len(self.trace) > 200:
            del self.trace[:100]

    @classmethod
    def from_dict(cls, value: Mapping[str, Any] | None,
                  policy: FlowPolicy | None = None) -> "FlowTracker":
        value = value if isinstance(value, Mapping) else {}
        tracker = cls(policy or FlowPolicy(),
                      FlowLabel.from_dict(value.get("label")))
        return tracker


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(
        value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
