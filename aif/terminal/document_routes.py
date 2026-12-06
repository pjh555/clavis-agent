"""Domain routes for document / office / writing (stage B migration)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .http_router import HttpRouter, json_response

Result = tuple[int, dict]


@dataclass
class DocumentRouteDependencies:
    annotations_state: Callable[[], dict]
    annotations_clear: Callable[[], dict]
    office_status: Callable[[], Result]
    annotate: Callable[[dict], Result]
    writing_assist: Callable[[dict], Result]


def register_document_routes(router: HttpRouter, deps: DocumentRouteDependencies) -> None:
    router.add("GET", "/v1/document/annotations",
               lambda r: json_response(deps.annotations_state()))
    router.add("POST", "/v1/document/annotations/clear",
               lambda r: json_response(deps.annotations_clear()))
    def office_status(request):
        status, payload = deps.office_status()
        return json_response(payload, status=status)

    router.add("GET", "/v1/office/status", office_status)

    def annotate(request):
        status, payload = deps.annotate(request.json())
        return json_response(payload, status=status)

    def assist(request):
        status, payload = deps.writing_assist(request.json())
        return json_response(payload, status=status)

    router.add("POST", "/v1/document/annotate", annotate)
    router.add("POST", "/v1/writing/assist", assist)
