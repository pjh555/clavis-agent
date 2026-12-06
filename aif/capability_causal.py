"""Causal-association layer for capability preconditions and effects.

This is not a full structural causal model.  It estimates conditional support
from real outcomes: how often a failure is associated with a missing
precondition, and how often a successful result exposes an effect.  Claims are
only promoted into planner semantics after enough support.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from dataclasses import dataclass
from typing import Any

from .capability_semantics import CapabilitySemantics
from .sqlite_store import sqlite_connection


@dataclass(frozen=True)
class CausalClaim:
    capability: str
    kind: str          # precondition | effect
    name: str
    support: int
    samples: int
    confidence: float

    def as_dict(self) -> dict[str, Any]:
        return {"capability": self.capability, "kind": self.kind,
                "name": self.name, "support": self.support,
                "samples": self.samples,
                "confidence": round(self.confidence, 3)}


def infer_preconditions(node: Any, ok: bool) -> list[str]:
    if ok:
        return []
    error = str(getattr(node, "error", "") or "").casefold()
    result = getattr(node, "result", {}) or {}
    text = " ".join((error, str(result))).casefold()
    found = []
    if any(word in text for word in ("permission", "denied", "授权", "权限")):
        found.append("permission_granted")
    if any(word in text for word in ("approval", "confirm", "确认", "审批")):
        found.append("confirmation")
    if any(word in text for word in ("device", "adb", "设备")):
        found.append("device_available")
    if any(word in text for word in ("foreground", "当前界面", "app changed")):
        found.append("foreground_verified")
    if any(word in text for word in ("not found", "没有找到", "target")):
        found.append("target_visible")
    if any(word in text for word in ("timeout", "超时", "network", "网络")):
        found.append("network_available")
    return list(dict.fromkeys(found))


def infer_effects(node: Any, ok: bool) -> list[str]:
    if not ok:
        return []
    result = getattr(node, "result", {}) or {}
    text = str(result).casefold()
    effects = ["state_changed"]
    if "foreground_after" in text:
        effects.append("foreground_changed")
    if "url" in text:
        effects.append("url_opened")
    if "path" in text:
        effects.append("file_changed")
    if "text" in text:
        effects.append("text_read")
    if any(word in text for word in ("playing", "播放")):
        effects.append("media_playing")
    if any(word in text for word in ("clipboard", "剪贴板")):
        effects.append("clipboard_changed")
    return effects


class CausalLearner:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self._ensure()

    def _ensure(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS capability_causal (
                    capability TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    name TEXT NOT NULL,
                    support INTEGER NOT NULL DEFAULT 0,
                    samples INTEGER NOT NULL DEFAULT 0,
                    updated_ts REAL NOT NULL,
                    PRIMARY KEY(capability, kind, name)
                )
            """)

    def observe_node(self, node: Any, ok: bool) -> None:
        capability = str(getattr(node, "capability", "") or "")
        if not capability:
            return
        causes = infer_preconditions(node, ok)
        effects = infer_effects(node, ok)
        now = time.time()
        with sqlite_connection(self.path) as db:
            if ok:
                # Every successful execution is a sample for effect support.
                for effect in effects:
                    self._upsert(db, capability, "effect", effect, 1, 1, now)
            else:
                for cause in causes:
                    self._upsert(db, capability, "precondition", cause, 1, 1, now)

    @staticmethod
    def _upsert(db, capability: str, kind: str, name: str,
                support: int, samples: int, now: float) -> None:
        db.execute(
            "INSERT INTO capability_causal(capability,kind,name,support,samples,"
            "updated_ts) VALUES(?,?,?,?,?,?) ON CONFLICT(capability,kind,name) "
            "DO UPDATE SET support=support+excluded.support,"
            "samples=samples+excluded.samples,updated_ts=excluded.updated_ts",
            (capability, kind, name, support, samples, now))

    def claims(self, capability: str, *, min_support: int = 1,
               min_confidence: float = 0.45) -> list[CausalClaim]:
        with sqlite_connection(self.path, rows=True) as db:
            rows = db.execute(
                "SELECT * FROM capability_causal WHERE capability=?",
                (str(capability),)).fetchall()
        result = []
        for row in rows:
            support = int(row["support"] or 0)
            samples = int(row["samples"] or 0)
            confidence = support / max(1, samples)
            if support >= min_support and confidence >= min_confidence:
                result.append(CausalClaim(
                    str(row["capability"]), str(row["kind"]),
                    str(row["name"]), support, samples, confidence))
        return result

    def merge(self, entry: CapabilitySemantics) -> CapabilitySemantics:
        claims = self.claims(entry.name)
        preconditions = list(entry.preconditions)
        effects = list(entry.effects)
        for claim in claims:
            if claim.kind == "precondition" and claim.name not in preconditions:
                preconditions.append(claim.name)
            elif claim.kind == "effect" and claim.name not in effects:
                effects.append(claim.name)
        from dataclasses import replace
        return replace(entry, preconditions=tuple(preconditions),
                       effects=tuple(effects))
