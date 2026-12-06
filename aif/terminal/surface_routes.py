"""Domain routes for analysis surfaces (stage B migration).

Business adapters register one handler per path; the transport layer only
decodes JSON and maps the returned (status, payload) pair.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .http_router import HttpRouter, json_response

Handler = Callable[[dict], tuple[int, dict]]


@dataclass
class SurfaceRouteDependencies:
    handlers: dict[str, Handler]


def register_surface_routes(router: HttpRouter, deps: SurfaceRouteDependencies) -> None:
    for key, handler in deps.handlers.items():
        method, path = key.split(" ", 1)

        def dispatch(request, _handler=handler, _method=method):
            if _method == "GET":
                payload = {key: values[-1]
                           for key, values in request.query.items() if values}
            else:
                payload = request.json()
            status, result = _handler(payload)
            return json_response(result, status=status)

        router.add(method, path, dispatch)
