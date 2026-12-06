"""Small dependency-free router for the Agent loopback HTTP adapter."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote, urlsplit


BodyLoader = Callable[[], dict]
Handler = Callable[["HttpRequest"], "HttpResponse"]
_UNSET = object()


class HttpRequest:
    def __init__(self, method: str, target: str, headers: Mapping[str, str] | None,
                 body_loader: BodyLoader, params: Mapping[str, str] | None = None):
        parsed = urlsplit(target)
        self.method = method.upper()
        self.target = target
        self.path = parsed.path
        self.query = parse_qs(parsed.query, keep_blank_values=True)
        self.headers = dict(headers or {})
        self.params = dict(params or {})
        self._body_loader = body_loader
        self._body: object = _UNSET

    def json(self) -> dict:
        if self._body is _UNSET:
            value = self._body_loader()
            self._body = value if isinstance(value, dict) else {}
        return dict(self._body)

    def query_one(self, name: str, default: str = "") -> str:
        values = self.query.get(name)
        return str(values[0]) if values else default

    def header(self, name: str, default: str = "") -> str:
        wanted = name.casefold()
        for key, value in self.headers.items():
            if key.casefold() == wanted:
                return str(value)
        return default


@dataclass(frozen=True)
class StreamResponse:
    """Streaming body: transport calls write(chunk) until the handler returns."""

    headers: Mapping[str, str] = field(default_factory=dict)
    write: Callable[[Callable[[bytes], None]], None] | None = None


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: object
    headers: Mapping[str, str] = field(default_factory=dict)


def json_response(body: object, status: int = 200, **headers: str) -> HttpResponse:
    return HttpResponse(status=status, body=body, headers=headers)


@dataclass(frozen=True)
class _Route:
    method: str
    template: str
    segments: tuple[str, ...]
    handler: Handler

    def match(self, method: str, path: str) -> dict[str, str] | None:
        if method != self.method:
            return None
        path_segments = tuple(segment for segment in path.split("/") if segment)
        if len(path_segments) != len(self.segments):
            return None
        params: dict[str, str] = {}
        for expected, actual in zip(self.segments, path_segments):
            if expected.startswith("{") and expected.endswith("}"):
                params[expected[1:-1]] = unquote(actual)
            elif expected != actual:
                return None
        return params


class HttpRouter:
    def __init__(self):
        self._routes: list[_Route] = []

    def routes(self) -> list[tuple[str, str]]:
        """Registered (method, template) pairs for contract checks."""
        return [(route.method, route.template) for route in self._routes]

    def add(self, method: str, template: str, handler: Handler) -> None:
        normalized_method = method.upper()
        if not template.startswith("/"):
            raise ValueError("route template must start with /")
        key = (normalized_method, template)
        if any((route.method, route.template) == key for route in self._routes):
            raise ValueError(f"duplicate route: {normalized_method} {template}")
        segments = tuple(segment for segment in template.split("/") if segment)
        self._routes.append(_Route(normalized_method, template, segments, handler))

    def dispatch(self, method: str, target: str, headers: Mapping[str, str] | None,
                 body_loader: BodyLoader) -> HttpResponse | None:
        path = urlsplit(target).path
        normalized_method = method.upper()
        for route in self._routes:
            params = route.match(normalized_method, path)
            if params is None:
                continue
            request = HttpRequest(normalized_method, target, headers, body_loader, params)
            return route.handler(request)
        return None
