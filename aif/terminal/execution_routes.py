"""HTTP routes for execution history replay and fork."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from .http_router import HttpRouter, json_response


@dataclass(frozen=True)
class ExecutionRouteDependencies:
    runs: Callable[[str, int], list[dict]]
    run: Callable[[str], Mapping | None]
    replay: Callable[[str], Mapping | None]
    fork: Callable[[str, str, bool], Mapping | None]


def register_execution_routes(router: HttpRouter,
                              deps: ExecutionRouteDependencies) -> None:
    router.add("GET", "/v1/aif/execution-runs", lambda request: json_response({
        "ok": True, "runs": deps.runs(
            request.query_one("task_id"),
            int(request.query_one("limit", "50") or 50))}))

    def replay(request):
        result = deps.replay(str(request.params.get("run_id") or ""))
        if result is None:
            return json_response({"ok": False, "error": "run not found"},
                                 status=404)
        return json_response({"ok": True, **dict(result)})

    def fork(request):
        body = request.json()
        result = deps.fork(
            str(request.params.get("run_id") or ""),
            str(body.get("task_id") or ""),
            body.get("persist") is not False)
        if result is None:
            return json_response({"ok": False, "error": "run not found"},
                                 status=404)
        return json_response({"ok": True, **dict(result)})

    def run(request):
        return json_response({
            "ok": True,
            "run": deps.run(str(request.params.get("run_id") or ""))})

    router.add("GET", "/v1/aif/execution-runs/{run_id}/replay", replay)
    router.add("POST", "/v1/aif/execution-runs/{run_id}/fork", fork)
    router.add("GET", "/v1/aif/execution-runs/{run_id}", run)
