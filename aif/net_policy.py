"""Outbound URL validation and pinned HTTP fetching.

The agent may read arbitrary user-supplied URLs.  Plain ``urllib.urlopen``
would happily reach loopback services, link-local metadata endpoints and
private networks, and a redirect could silently move the request there.

This module resolves the host first, rejects non-global addresses, then
connects to the validated address while keeping the original Host header and
TLS SNI.  Every redirect hop is revalidated.  The ``transport`` parameter
exists so tests can exercise the policy without opening sockets.
"""
from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import urllib.parse
from dataclasses import dataclass, replace
from typing import Callable, Iterable, Sequence

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) ClavisAgent/1 Safari/537.36"
)
DEFAULT_TIMEOUT = 20.0
DEFAULT_MAX_BYTES = 2_000_000
DEFAULT_MAX_REDIRECTS = 5
MAX_URL_LENGTH = 4_096

_REDIRECT_CODES = frozenset((301, 302, 303, 307, 308))
_BLOCKED_HOST_SUFFIXES = (".local", ".internal", ".localhost", ".home.arpa")
_BLOCKED_HOSTS = frozenset(("localhost", "localhost.localdomain"))


class UnsafeUrlError(ValueError):
    """The URL resolves to an address the agent must not contact."""


class FetchError(RuntimeError):
    """The request could not be completed after policy validation."""


@dataclass(frozen=True)
class ParsedTarget:
    url: str
    scheme: str
    host: str
    port: int
    path: str
    ips: tuple[str, ...]
    host_header: str


@dataclass(frozen=True)
class FetchResult:
    url: str
    final_url: str
    status: int
    headers: dict[str, str]
    body: bytes
    truncated: bool = False


Resolver = Callable[..., Sequence[tuple]]


def validate_url(url: str, *, allow_private: bool = False,
                 allowed_hosts: Iterable[str] | None = None,
                 resolver: Resolver = socket.getaddrinfo) -> ParsedTarget:
    """Validate one URL and return a pinned target.

    Raises ``UnsafeUrlError`` for schemes, credentials, hosts or addresses
    outside the allowed public space.
    """
    raw = str(url or "").strip()
    if not raw:
        raise UnsafeUrlError("URL 不能为空")
    if len(raw) > MAX_URL_LENGTH:
        raise UnsafeUrlError("URL 过长")
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError as error:
        raise UnsafeUrlError("URL 格式无效") from error
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise UnsafeUrlError("只允许 http/https URL")
    if parsed.username or parsed.password:
        raise UnsafeUrlError("URL 不允许包含用户名或密码")
    host = parsed.hostname
    if not host:
        raise UnsafeUrlError("URL 缺少主机名")
    try:
        host_ascii = host.encode("idna").decode("ascii")
    except UnicodeError as error:
        raise UnsafeUrlError("URL 主机名无法解析") from error
    host_ascii = host_ascii.rstrip(".").lower()
    if host_ascii in _BLOCKED_HOSTS or any(
            host_ascii.endswith(suffix) for suffix in _BLOCKED_HOST_SUFFIXES):
        raise UnsafeUrlError(f"拒绝访问本机/内部主机：{host_ascii}")
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as error:
        raise UnsafeUrlError("URL 端口无效") from error
    if not 0 < port <= 65_535:
        raise UnsafeUrlError("URL 端口无效")
    if allowed_hosts:
        allowlist = tuple(str(item).strip().lower() for item in allowed_hosts
                          if str(item).strip())
        if allowlist and not _host_allowed(host_ascii, allowlist):
            raise UnsafeUrlError(f"主机不在出站白名单中：{host_ascii}")
    ips = _resolve_host(host_ascii, port, resolver=resolver,
                        allow_private=allow_private)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    return ParsedTarget(
        url=raw, scheme=scheme, host=host_ascii, port=port, path=path,
        ips=ips, host_header=_host_header(host_ascii, port, scheme),
    )


def safe_fetch(url: str, *, timeout: float = DEFAULT_TIMEOUT,
               max_bytes: int = DEFAULT_MAX_BYTES,
               max_redirects: int = DEFAULT_MAX_REDIRECTS,
               allow_private: bool = False,
               allowed_hosts: Iterable[str] | None = None,
               resolver: Resolver = socket.getaddrinfo,
               user_agent: str = DEFAULT_USER_AGENT,
               transport: Callable[[ParsedTarget, float, int, str], FetchResult] | None = None
               ) -> FetchResult:
    """Fetch a URL under the outbound policy.

    ``transport`` is injectable for tests; production callers leave it unset.
    """
    current = str(url or "").strip()
    limit = max(0, int(max_redirects))
    for _ in range(limit + 1):
        target = validate_url(current, allow_private=allow_private,
                              allowed_hosts=allowed_hosts, resolver=resolver)
        request = transport or _request_once
        result = request(target, max(0.1, float(timeout)),
                         max(0, int(max_bytes)), str(user_agent))
        if result.status not in _REDIRECT_CODES:
            return replace(result, final_url=current)
        location = str(result.headers.get("location") or "").strip()
        if not location:
            return replace(result, final_url=current)
        current = urllib.parse.urljoin(current, location)
    raise FetchError("重定向次数超过上限")


def _host_allowed(host: str, allowlist: Sequence[str]) -> bool:
    for item in allowlist:
        if item.startswith("*."):
            if host.endswith(item[1:]):
                return True
        elif item.startswith("."):
            if host == item[1:] or host.endswith(item):
                return True
        elif host == item or host.endswith("." + item):
            return True
    return False


def _resolve_host(host: str, port: int, *, resolver: Resolver,
                  allow_private: bool) -> tuple[str, ...]:
    # A literal address must not depend on the resolver: a poisoned or
    # permissive resolver must not make 127.0.0.1 look public.
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if literal.version == 6 and literal.ipv4_mapped:
            literal = literal.ipv4_mapped
        if not allow_private and not _is_public(literal):
            raise UnsafeUrlError(f"拒绝访问非公网地址：{literal}")
        return (str(literal),)
    try:
        infos = resolver(host, port, type=socket.SOCK_STREAM)
    except (OSError, socket.gaierror) as error:
        raise FetchError(f"无法解析主机 {host}: {error}") from error
    addresses: list[str] = []
    for info in infos or ():
        try:
            raw = str(info[4][0]).split("%", 1)[0]
        except (IndexError, TypeError):
            continue
        try:
            address = ipaddress.ip_address(raw)
        except ValueError:
            continue
        if address.version == 6 and address.ipv4_mapped:
            address = address.ipv4_mapped
        if not allow_private and not _is_public(address):
            raise UnsafeUrlError(f"拒绝访问非公网地址：{address}")
        text = str(address)
        if text not in addresses:
            addresses.append(text)
    if not addresses:
        raise FetchError(f"主机没有可用地址：{host}")
    return tuple(addresses)


def _is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if (address.is_private or address.is_loopback or address.is_link_local
            or address.is_multicast or address.is_reserved
            or address.is_unspecified):
        return False
    return bool(address.is_global)


def _host_header(host: str, port: int, scheme: str) -> str:
    literal = host
    if ":" in host and not host.startswith("["):
        literal = "[" + host + "]"
    default = 443 if scheme == "https" else 80
    return literal if port == default else f"{literal}:{port}"


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that dials the validated IP, not a fresh DNS answer."""

    def __init__(self, host: str, ip: str, port: int, timeout: float):
        super().__init__(host, port, timeout=timeout)
        self._pinned_ip = ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._pinned_ip, self.port),
                                             self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection with SNI/certificate hostname separate from the IP."""

    def __init__(self, host: str, ip: str, port: int, context: ssl.SSLContext,
                 timeout: float):
        super().__init__(host, port, timeout=timeout, context=context)
        self._pinned_ip = ip

    def connect(self) -> None:
        sock = socket.create_connection((self._pinned_ip, self.port),
                                        self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def _request_once(target: ParsedTarget, timeout: float, max_bytes: int,
                  user_agent: str) -> FetchResult:
    context = ssl.create_default_context()
    errors: list[str] = []
    for address in target.ips:
        connection = None
        try:
            if target.scheme == "https":
                connection = _PinnedHTTPSConnection(
                    target.host, address, target.port, context, timeout)
            else:
                connection = _PinnedHTTPConnection(
                    target.host, address, target.port, timeout)
            connection.request("GET", target.path, headers={
                "Host": target.host_header,
                "User-Agent": user_agent,
                "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.7",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Accept-Encoding": "identity",
                "Connection": "close",
            })
            response = connection.getresponse()
            body = response.read(max_bytes + 1) if max_bytes else b""
            truncated = max_bytes > 0 and len(body) > max_bytes
            if truncated:
                body = body[:max_bytes]
            headers = {str(name).lower(): str(value)
                       for name, value in response.getheaders()}
            return FetchResult(
                url=target.url, final_url=target.url, status=int(response.status),
                headers=headers, body=body, truncated=truncated,
            )
        except (OSError, ssl.SSLError, http.client.HTTPException) as error:
            errors.append(f"{address}: {error}")
        finally:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
    raise FetchError("; ".join(errors) or "无法连接目标主机")
