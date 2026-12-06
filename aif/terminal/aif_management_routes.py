"""AIF diagnostics, artifact and plan-management routes."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .http_router import HttpRouter, json_response


@dataclass(frozen=True)
class AifManagementDependencies:
    runtime: Callable[[], Any]
    artifacts: Callable[[], Any]


def register_aif_management_routes(
        router: HttpRouter, deps: AifManagementDependencies) -> None:
    runtime = deps.runtime

    def simulate_plan(request):
        from aif.planning.models import TaskPlan
        from aif.planning.simulator import simulate_plan
        body = request.json()
        plan = TaskPlan.from_dict(body.get("plan") or {})
        result = simulate_plan(
            plan, semantics=runtime().capability_semantics,
            app=str(body.get("app") or ""),
            foreground=str(body.get("foreground") or ""),
            text=str(body.get("text") or ""),
            strict=body.get("strict") is True)
        return json_response({"ok": result.ok, **result.as_dict()})

    def capability_scm(request):
        name = str(request.query_one("name") or "").strip()
        if not name:
            return json_response({"ok": False,
                                  "error": "name query parameter required"})
        return json_response({"ok": True,
                              **runtime().capability_learner.scm_summary(name)})

    def causal_discovery(request):
        capability = str(request.query_one("capability") or "").strip()
        result = runtime().capability_learner.discovery.discover(
            capability,
            alpha=float(request.query_one("alpha", "0.05") or 0.05),
            max_cond=int(request.query_one("max_cond", "2") or 2),
            method=str(request.query_one("method", "knn") or "knn"))
        return json_response({"ok": True, **result.as_dict()})

    router.add("POST", "/v1/aif/plan/simulate", simulate_plan)
    router.add("GET", "/v1/aif/capability-causal", lambda request: json_response({
        "ok": True, "claims": [
            claim.as_dict() for claim in
            runtime().capability_learner.causal.claims(
                request.query_one("name"),
                min_support=int(request.query_one("min_support", "1") or 1))]}))
    router.add("GET", "/v1/aif/capability-scm", capability_scm)
    router.add("GET", "/v1/aif/causal-discovery", causal_discovery)
    router.add("GET", "/v1/aif/memory/conflicts", lambda request: json_response({
        "ok": True, "conflicts": [item.as_dict() for item in
                                  runtime().unified_memory.conflicts.recent(
                                      int(request.query_one("limit", "50") or 50))]}))
    router.add("GET", "/v1/aif/capability-semantics", lambda request: json_response({
        "ok": True, "semantics": runtime().capability_semantics.as_dict(),
        "learning": runtime().capability_learner.snapshot(
            int(request.query_one("limit", "50") or 50))}))
    router.add("POST", "/v1/aif/artifacts/gc", lambda request: json_response({
        "ok": True, **deps.artifacts().gc(
            max_age_days=float(request.json().get("max_age_days") or 0),
            max_count=int(request.json().get("max_count") or 0),
            max_bytes=int(request.json().get("max_bytes") or 0),
            keep_pinned=request.json().get("keep_pinned") is not False,
            include_referenced=request.json().get("include_referenced") is True,
            dry_run=request.json().get("dry_run") is True)}))
    router.add("GET", "/v1/aif/plans", lambda request: json_response({
        "ok": True, "plans": runtime().planning.store.list(
            limit=int(request.query_one("limit", "50") or 50))}))
    router.add("DELETE", "/v1/aif/tasks/{task_id}", lambda request: json_response({
        "ok": True, "deleted": runtime().delete_task(
            str(request.params.get("task_id") or ""),
            purge_session=request.query_one("purge_session") == "true")}))
    router.add("DELETE", "/v1/aif/plans/{plan_id}", lambda request: json_response({
        "ok": True, "deleted": runtime().planning.store.delete(
            str(request.params.get("plan_id") or ""))}))
    router.add("POST", "/v1/aif/artifacts/release", lambda request: json_response({
        "ok": True, "released": deps.artifacts().release_owner(
            str(request.json().get("owner_type") or "task"),
            str(request.json().get("owner_id") or ""))}))
    router.add("GET", "/v1/aif/artifacts/stats", lambda request: json_response({
        "ok": True, **deps.artifacts().stats()}))
    router.add("GET", "/v1/aif/world-model", lambda request: json_response({
        "ok": True, **runtime().world_model.snapshot()}))
    router.add("GET", "/v1/aif/semantic-graph", lambda request: json_response({
        "ok": True,
        "gnn": runtime().unified_memory.gnn_resolver.snapshot(),
        **runtime().unified_memory.semantic_learner.snapshot(
            int(request.query_one("limit", "200") or 200))}))
    router.add("GET", "/v1/aif/utility", lambda request: json_response({
        "ok": True, "weights": runtime().utility_learner.snapshot(
            int(request.query_one("limit", "50") or 50))}))
    router.add("GET", "/v1/aif/memory/recall", lambda request: json_response({
        "ok": True, "hits": [hit.as_dict() for hit in
                             runtime().unified_memory.recall(
                                 request.query_one("query"),
                                 session_id=request.query_one("session_id"),
                                 goal=request.query_one("goal"),
                                 limit=int(request.query_one("limit", "12") or 12))]}))
