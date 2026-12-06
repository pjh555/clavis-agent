"""Terminal-side composition for planning verifiers.

Android and Linux snapshot readers are injected here.  The planning core and
the adapters stay independent; only this composition file knows both sides.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping

from ..adapters import (
    AndroidSnapshot, AndroidVerifier, CompositeVerifier, LinuxSnapshot,
    LinuxVerifier,
)
from ..planning import CapabilityPlanExecutor, PlanService, PlanRun, TaskPlan


@dataclass(frozen=True)
class PlanningSnapshotPorts:
    android: Callable[[], AndroidSnapshot] | None = None
    linux: Callable[[], LinuxSnapshot] | None = None


def build_plan_verifier(ports: PlanningSnapshotPorts | None = None) -> CompositeVerifier:
    ports = ports or PlanningSnapshotPorts()
    verifiers = {}
    if ports.android is not None:
        verifiers["android"] = AndroidVerifier(ports.android)
    if ports.linux is not None:
        verifiers["linux"] = LinuxVerifier(ports.linux)
    return CompositeVerifier(verifiers)


def android_snapshot(perception: Any) -> AndroidSnapshot:
    """Read an Android planning snapshot from a terminal perception port."""
    foreground = perception.android_foreground() or {}
    node_getter = getattr(perception, "android_nodes", None)
    media_getter = getattr(perception, "android_media", None)
    ocr_getter = getattr(perception, "ocr", None)
    try:
        nodes = node_getter() if callable(node_getter) else []
    except Exception:
        nodes = []
    try:
        media = media_getter() if callable(media_getter) else {}
    except Exception:
        media = {}
    try:
        ocr_text = ocr_getter() if callable(ocr_getter) else ""
    except Exception:
        ocr_text = ""
    return AndroidSnapshot(
        foreground=foreground if isinstance(foreground, Mapping) else {},
        nodes=[item for item in nodes or [] if isinstance(item, Mapping)],
        ocr_text=str(ocr_text or ""),
        media=dict(media) if isinstance(media, Mapping) else {},
    )


def linux_snapshot(perception: Any) -> LinuxSnapshot:
    """Read a Linux/Niri planning snapshot from a terminal perception port."""
    window = perception.focused_window() or {}
    try:
        a11y = perception.a11y(limit=400) or {}
    except Exception:
        a11y = {}
    nodes = [item for item in a11y.get("nodes") or []
             if isinstance(item, Mapping)] if isinstance(a11y, Mapping) else []
    text = " ".join(
        str(item.get("name") or item.get("text") or "").strip()
        for item in nodes
        if str(item.get("name") or item.get("text") or "").strip())
    try:
        rows = perception.recent_activity() or []
    except Exception:
        rows = []
    if not isinstance(rows, list):
        rows = []
    url = next((str(item.get("url") or "") for item in reversed(rows)
                if isinstance(item, Mapping)
                and str(item.get("kind") or "") == "web"
                and str(item.get("url") or "")), "")
    try:
        mpris = perception.mpris() or []
    except Exception:
        mpris = []
    if not isinstance(mpris, list):
        mpris = []
    media = dict(mpris[0]) if mpris and isinstance(mpris[0], Mapping) else {}
    return LinuxSnapshot(
        window=window if isinstance(window, Mapping) else {},
        a11y_text=text, url=url, nodes=nodes, media=media,
    )


def build_plan_executor(registry: Any, ports: PlanningSnapshotPorts | None = None,
                        *, session_id: str = "", task_id: str = "",
                        confirmed: bool = False) -> CapabilityPlanExecutor:
    return CapabilityPlanExecutor(
        registry, session_id=session_id, task_id=task_id, confirmed=confirmed,
        verifier=build_plan_verifier(ports).verify,
    )


def run_plan(service: PlanService, plan: TaskPlan, registry: Any,
             ports: PlanningSnapshotPorts | None = None, *,
             session_id: str = "", task_id: str = "",
             cancellation=None, persist: bool = True) -> PlanRun:
    return service.run(
        plan,
        build_plan_executor(registry, ports, session_id=session_id,
                            task_id=task_id),
        cancellation=cancellation, persist=persist,
    )
