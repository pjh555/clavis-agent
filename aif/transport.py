"""Small HTTP transport shared by the DeepSeek client and the daemon.

Only the Python standard library is used.  The class is intentionally thin so
the same request/response contract can later be implemented by libcurl in the
C++20 core.
"""
from __future__ import annotations

import json
import mimetypes
import os
import random
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping


class TransportError(RuntimeError):
    def __init__(self, message: str, *, status: int = 0, detail: str = "",
                 url: str = "", retryable: bool = False,
                 retry_after: float = 0.0):
        super().__init__(message)
        self.status = status
        self.detail = detail
        self.url = url
        self.retryable = retryable
        self.retry_after = retry_after


@dataclass
class HttpResponse:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    url: str = ""

    def json(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8", "replace"))
        except ValueError as error:
            raise TransportError("response is not JSON", status=self.status,
                                 detail=self.body[:800].decode("utf-8", "replace"),
                                 url=self.url) from error


@dataclass
class MultipartFile:
    field: str
    path: str
    filename: str = ""
    content_type: str = ""

    def resolved(self) -> tuple[str, bytes, str]:
        path = Path(self.path).expanduser()
        data = path.read_bytes()
        name = self.filename or path.name
        mime = self.content_type or mimetypes.guess_type(name)[0] or "application/octet-stream"
        return name, data, mime


def encode_multipart(fields: Mapping[str, Any], files: list[MultipartFile]) -> tuple[bytes, str]:
    boundary = "----aif" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for key, value in fields.items():
        if value is None:
            continue
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode())
        chunks.append(str(value).encode("utf-8"))
        chunks.append(b"\r\n")
    for item in files:
        name, data, mime = item.resolved()
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(
            f'Content-Disposition: form-data; name="{item.field}"; filename="{name}"\r\n'.encode()
        )
        chunks.append(f"Content-Type: {mime}\r\n\r\n".encode())
        chunks.append(data)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def request(method: str, url: str, *, headers: Mapping[str, str] | None = None,
            json_body: Any = None, data: bytes | None = None,
            timeout: float = 120.0, max_bytes: int = 64 * 1024 * 1024,
            retries: int = 0, retry_backoff: float = 0.4,
            sleep: Any = time.sleep) -> HttpResponse:
    merged = {"Accept": "application/json"}
    if headers:
        merged.update({str(k): str(v) for k, v in headers.items()})
    body = data
    if json_body is not None:
        body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        merged.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=body, headers=merged, method=method.upper())
    attempts = max(0, int(retries)) + 1
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                raw = response.read(max_bytes)
                return HttpResponse(status=getattr(response, "status", 200),
                                    headers={k.lower(): v for k, v in response.headers.items()},
                                    body=raw, url=url)
        except urllib.error.HTTPError as error:
            detail = error.read(8192).decode("utf-8", "replace")
            retryable = error.code in (408, 409, 425, 429) or error.code >= 500
            retry_after = _retry_after(error.headers.get("Retry-After"))
            failure = TransportError(
                f"HTTP {error.code}", status=error.code, detail=detail,
                url=url, retryable=retryable, retry_after=retry_after)
        except urllib.error.URLError as error:
            failure = TransportError(f"cannot connect: {error.reason}", url=url,
                                     retryable=True)
        except TimeoutError as error:
            failure = TransportError("request timed out", url=url,
                                     retryable=True)
        if not failure.retryable or attempt + 1 >= attempts:
            raise failure
        delay = failure.retry_after or (
            retry_backoff * (2 ** attempt) + random.uniform(0.0, 0.2))
        sleep(max(0.0, min(8.0, delay)))
    raise TransportError("request retry exhausted", url=url, retryable=True)


def _retry_after(value: Any) -> float:
    try:
        return max(0.0, min(30.0, float(str(value or "0"))))
    except (TypeError, ValueError):
        return 0.0


def stream_lines(url: str, body: Any, *, headers: Mapping[str, str] | None = None,
                 timeout: float = 120.0):
    """Yield decoded SSE/NDJSON lines from a POST response.

    Unlike ``request`` this intentionally does not buffer the whole body.
    Retries are the caller's responsibility because a partially consumed
    stream is not safely replayable.
    """
    merged = {"Accept": "text/event-stream", "Content-Type": "application/json"}
    if headers:
        merged.update({str(k): str(v) for k, v in headers.items()})
    req = urllib.request.Request(
        url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=merged, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            for raw in response:
                yield raw.decode("utf-8", "replace").rstrip("\r\n")
    except urllib.error.HTTPError as error:
        detail = error.read(8192).decode("utf-8", "replace")
        retryable = error.code in (408, 409, 425, 429) or error.code >= 500
        raise TransportError(f"HTTP {error.code}", status=error.code,
                             detail=detail, url=url,
                             retryable=retryable) from error
    except urllib.error.URLError as error:
        raise TransportError(f"cannot connect: {error.reason}", url=url,
                             retryable=True) from error
    except TimeoutError as error:
        raise TransportError("stream timed out", url=url,
                             retryable=True) from error


def get_json(url: str, *, headers: Mapping[str, str] | None = None,
             timeout: float = 60.0, retries: int = 2) -> Any:
    return request("GET", url, headers=headers, timeout=timeout,
                   retries=retries).json()


def post_json(url: str, body: Any, *, headers: Mapping[str, str] | None = None,
              timeout: float = 120.0, retries: int = 2) -> Any:
    return request("POST", url, headers=headers, json_body=body,
                   timeout=timeout, retries=retries).json()


def post_multipart(url: str, fields: Mapping[str, Any], files: list[MultipartFile], *,
                   headers: Mapping[str, str] | None = None,
                   timeout: float = 180.0) -> Any:
    data, content_type = encode_multipart(fields, files)
    merged = dict(headers or {})
    merged["Content-Type"] = content_type
    return request("POST", url, headers=merged, data=data, timeout=timeout).json()


def download(url: str, dest: str, *, headers: Mapping[str, str] | None = None,
             timeout: float = 300.0) -> str:
    """Download a binary response (e.g. DeepSeek TTS WAV) atomically."""
    target = Path(dest).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".part")
    merged = dict(headers or {})
    req = urllib.request.Request(url, headers=merged, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as response, open(tmp, "wb") as handle:
        while True:
            chunk = response.read(1024 * 256)
            if not chunk:
                break
            handle.write(chunk)
    os.replace(tmp, target)
    return str(target)
