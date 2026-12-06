"""System and configuration routes for an Agent terminal adapter."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from .http_router import HttpRouter, json_response


@dataclass(frozen=True)
class SystemRouteDependencies:
    health: Callable[[], Mapping]
    load_config: Callable[[], Mapping]
    patch_config: Callable[[Mapping], Mapping]
    diagnostics: Callable[[], Mapping] | None = None


def register_system_routes(router: HttpRouter, deps: SystemRouteDependencies) -> None:
    router.add("GET", "/health", lambda _request: json_response(dict(deps.health())))
    if deps.diagnostics is not None:
        router.add("GET", "/v1/health",
                   lambda _request: json_response(dict(deps.diagnostics())))
    router.add("GET", "/v1/config",
               lambda _request: json_response(dict(deps.load_config())))
    router.add("POST", "/v1/config",
               lambda request: json_response(dict(deps.patch_config(request.json()))))
