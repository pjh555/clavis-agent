"""Domain routes for file transfer (stage B migration)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .http_router import HttpRouter, json_response


@dataclass
class TransferRouteDependencies:
    devices: Callable[[], dict]
    jobs: Callable[[int], list[dict]]
    get_job: Callable[[str], dict | None]
    send: Callable[[str, str, str], dict]
    pull: Callable[[str, str, str], dict]
    receive: Callable[[str, int], dict]
    cancel: Callable[[str], bool]


def _status(result: dict) -> Any:
    return json_response(result, status=200 if result.get("ok") else 400)


def register_transfer_routes(router: HttpRouter, deps: TransferRouteDependencies) -> None:
    router.add("GET", "/v1/transfer/devices", lambda r: json_response(deps.devices()))

    def jobs(request):
        try:
            limit = int(request.query_one("limit", "20") or 20)
        except ValueError:
            limit = 20
        return json_response({"ok": True, "jobs": deps.jobs(limit)})

    def job(request):
        result = deps.get_job(request.params["job_id"])
        if not result:
            return json_response({"ok": False, "error": "任务不存在"}, status=404)
        return json_response({"ok": True, "job": result})

    def send(request):
        body = request.json()
        return _status(deps.send(str(body.get("path") or ""),
                                 str(body.get("device") or ""),
                                 str(body.get("remote_dir") or "")))

    def pull(request):
        body = request.json()
        return _status(deps.pull(str(body.get("remote_path") or ""),
                                 str(body.get("device") or ""),
                                 str(body.get("local_dir") or "")))

    def receive(request):
        body = request.json()
        try:
            port = int(body.get("port") or 0)
        except (TypeError, ValueError):
            port = 0
        return _status(deps.receive(str(body.get("phone_ip") or ""), port))

    def cancel(request):
        ok = deps.cancel(request.params["job_id"])
        return json_response({"ok": ok, "job": deps.get_job(request.params["job_id"])},
                             status=200 if ok else 404)

    router.add("GET", "/v1/transfer/jobs", jobs)
    router.add("GET", "/v1/transfer/jobs/{job_id}", job)
    router.add("POST", "/v1/transfer/send", send)
    router.add("POST", "/v1/transfer/pull", pull)
    router.add("POST", "/v1/transfer/receive", receive)
    router.add("POST", "/v1/transfer/jobs/{job_id}/cancel", cancel)
