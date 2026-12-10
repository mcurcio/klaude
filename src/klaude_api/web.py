"""A small HTTP router over http.server; each API is a set of Route rows.

The router gives every route 404/405, the cross-site guard on every method
outside SAFE_METHODS, the body limit, the security headers and one log line
per request. It does not authenticate: the guard is CSRF defence only, and
who can reach the server is decided outside it (a network policy, the
installer's authenticating proxy). Every request on every listener must also
name an allowed Host (HostAllowlist: loopback, the pod's own addresses and the
names the installer gives), which stops a DNS-rebinding page, whose requests
carry its own name, from reaching the API through any path. It never logs a
path's query or a body.
"""

from __future__ import annotations

import errno
import ipaddress
import json
import re
import socket
import sys
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Final, NoReturn
from urllib.parse import parse_qsl, urlsplit

__all__ = [
    "MAX_BODY_BYTES",
    "SAFE_METHODS",
    "SECURITY_HEADERS",
    "Handler",
    "HostAllowlist",
    "Request",
    "Response",
    "Route",
    "Router",
    "guard_host",
    "guard_unsafe",
    "make_server",
    "serve",
]

SAFE_METHODS: Final = frozenset({"GET", "HEAD"})
MAX_BODY_BYTES: Final = 4096
SECURITY_HEADERS: Final[tuple[tuple[str, str], ...]] = (
    (
        "Content-Security-Policy",
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    ),
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
)

_JSON: Final = "application/json"
# Every interface, IPv6 and IPv4 on one dual-stack socket (the kubelet probes the pod's primary IP, which is IPv6
# on an IPv6-only or IPv6-first cluster); IPv4 alone where the kernel has no IPv6. The pod's network policy
# decides who reaches it.
_ALL_INTERFACES_V6: Final = "::"
_ALL_INTERFACES_V4: Final = "0.0.0.0"  # noqa: S104
# The errors of a kernel without IPv6, the only ones that fall back to IPv4.
_NO_IPV6: Final = frozenset({errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL, errno.EPROTONOSUPPORT})
_SOCKET_TIMEOUT_S: Final = 10.0
_PARAM: Final = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_LITERAL: Final = re.compile(r"[A-Za-z0-9._~-]+")
_PARAM_VALUE: Final = "[A-Za-z0-9_-]{1,64}"
# Every method a handler answers; the router gives an unrouted one 405.
_METHODS: Final = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
# A Host field value (RFC 9110 7.2): a bracketed IPv6 address or a name (an IPv4 address is one), then an optional
# port. Nothing else: no userinfo, no path.
_HOST_FIELD: Final = re.compile(r"(?:\[(?P<v6>[0-9A-Fa-f:.]+)\]|(?P<name>[A-Za-z0-9.-]+))(?::[0-9]{1,5})?")
# One DNS name (RFC 1123 labels): what HostAllowlist.entry takes besides an IP address.
_DNS_LABEL: Final = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_MAX_DNS_NAME: Final = 253
_LOCALHOST: Final = "localhost"

type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


@dataclass(frozen=True)
class Request:
    method: str
    path: str  # without the query
    query: Mapping[str, str]  # first value per key
    headers: Mapping[str, str]  # names lower-cased
    body: bytes
    params: Mapping[str, str] = field(default_factory=dict)  # filled by Router


@dataclass(frozen=True)
class Response:
    status: HTTPStatus
    body: bytes
    content_type: str
    headers: tuple[tuple[str, str], ...] = ()

    @staticmethod
    def json(status: HTTPStatus, payload: Mapping[str, object]) -> Response:
        return Response(status, json.dumps(payload, separators=(",", ":")).encode(), _JSON)

    @staticmethod
    def error(status: HTTPStatus, code: str) -> Response:
        return Response.json(status, {"error": code})


Handler = Callable[[Request], Response]


@dataclass(frozen=True)
class Route:
    method: str
    # e.g. '/api/v1/login/{attempt}/code'; a '{name}' segment matches [A-Za-z0-9_-]{1,64}
    template: str
    handler: Handler
    name: str  # logged instead of the raw path


def _compile(template: str) -> re.Pattern[str]:
    """The template as a full-match pattern; ValueError when malformed."""
    if template == "/":
        return re.compile("/")
    if not template.startswith("/"):
        raise ValueError(f"route template must start with '/': {template!r}")
    names: set[str] = set()
    parts: list[str] = []
    for segment in template[1:].split("/"):
        param = _PARAM.fullmatch(segment)
        if param is not None:
            if param.group(1) in names:
                raise ValueError(f"route template repeats {{{param.group(1)}}}: {template!r}")
            names.add(param.group(1))
            parts.append(f"(?P<{param.group(1)}>{_PARAM_VALUE})")
        elif _LITERAL.fullmatch(segment):
            parts.append(re.escape(segment))
        else:
            raise ValueError(f"malformed route template segment {segment!r}: {template!r}")
    return re.compile("/" + "/".join(parts))


def _secured(response: Response) -> Response:
    return replace(response, headers=response.headers + SECURITY_HEADERS)


def _log_stderr(line: str) -> None:
    print(f"klaude-api: {line}", file=sys.stderr, flush=True)


class Router:
    """Dispatches a request to its Route."""

    def __init__(self, routes: Iterable[Route]) -> None:
        """ValueError on a duplicate (method, template) or a malformed template."""
        self._routes: list[tuple[Route, re.Pattern[str]]] = []
        seen: set[tuple[str, str]] = set()
        for route in routes:
            key = (route.method, route.template)
            if key in seen:
                raise ValueError(f"duplicate route {route.method} {route.template}")
            seen.add(key)
            self._routes.append((route, _compile(route.template)))

    def dispatch(self, request: Request) -> tuple[Response, str]:
        """Returns (response, route name or '-').

        - 404 not_found; 405 method_not_allowed with an Allow header.
        - For a method outside SAFE_METHODS, guard_unsafe runs before the handler.
        - A handler exception -> 500 internal_error; the exception type is
          logged, never its message.
        - SECURITY_HEADERS are added to every response, errors included.
        """
        response, name = self._dispatch(request)
        return _secured(response), name

    def _dispatch(self, request: Request) -> tuple[Response, str]:
        allowed: set[str] = set()
        # HEAD is answered by the GET route, without the body.
        method = "GET" if request.method == "HEAD" else request.method
        for route, pattern in self._routes:
            match = pattern.fullmatch(request.path)
            if match is None:
                continue
            allowed.add(route.method)
            if route.method == method:
                return self._run(route, replace(request, params=match.groupdict()))
        if not allowed:
            return Response.error(HTTPStatus.NOT_FOUND, "not_found"), "-"
        if "GET" in allowed:
            allowed.add("HEAD")
        refused = Response.error(HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed")
        return replace(refused, headers=(("Allow", ", ".join(sorted(allowed))),)), "-"

    @staticmethod
    def _run(route: Route, request: Request) -> tuple[Response, str]:
        if request.method not in SAFE_METHODS:
            refused = guard_unsafe(request)
            if refused is not None:
                return refused, route.name
        try:
            return route.handler(request), route.name
        except Exception as exc:
            _log_stderr(f"route {route.name} raised {type(exc).__name__}")
            return Response.error(HTTPStatus.INTERNAL_SERVER_ERROR, "internal_error"), route.name


def guard_unsafe(request: Request) -> Response | None:
    """CSRF defence, not authentication. None allows.

    - 403 cross_site when Sec-Fetch-Site is present and not 'same-origin'.
    - 403 bad_origin when Origin is missing or its netloc != the Host header.
    - 415 json_required unless the Content-Type media type is application/json.
    """
    site = request.headers.get("sec-fetch-site")
    if site is not None and site != "same-origin":
        return Response.error(HTTPStatus.FORBIDDEN, "cross_site")
    origin = request.headers.get("origin")
    host = request.headers.get("host")
    if not origin or not host or urlsplit(origin).netloc.lower() != host.lower():
        return Response.error(HTTPStatus.FORBIDDEN, "bad_origin")
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != _JSON:
        return Response.error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "json_required")
    return None


def _unmapped(ip: IPAddress) -> IPAddress:
    """An IPv4-mapped IPv6 address as its IPv4 address (the dual-stack listener's IPv4 peers arrive mapped)."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


@dataclass(frozen=True)
class HostAllowlist:
    """The Host names and addresses the API answers for, besides loopback.

    The DNS-rebinding defence: a page whose own name an attacker re-pointed at
    the API sends that name as its Host, and the name is on no list. localhost
    and every loopback address are always allowed (kubectl port-forward, in-pod
    callers); names compare case-insensitively and exactly (no wildcard, no
    trailing-dot folding); the port is not judged.
    """

    names: frozenset[str] = frozenset()  # lower-case DNS names
    addresses: frozenset[IPAddress] = frozenset()

    @staticmethod
    def entry(raw: str) -> str | IPAddress:
        """One allowed host: an IP address (IPv6 without brackets), or a DNS name, lower-cased.

        ValueError (naming no value) when it is neither, or carries a port.
        """
        try:
            return _unmapped(ipaddress.ip_address(raw))
        except ValueError:
            pass
        name = raw.lower()
        if len(name) > _MAX_DNS_NAME or not all(_DNS_LABEL.fullmatch(label) for label in name.split(".")):
            raise ValueError("not an IP address or a DNS name")
        return name

    @classmethod
    def of(cls, entries: Iterable[str]) -> HostAllowlist:
        """The allowlist of these entries (each as HostAllowlist.entry); ValueError on a malformed one."""
        names: set[str] = set()
        addresses: set[IPAddress] = set()
        for raw in entries:
            parsed = cls.entry(raw)
            if isinstance(parsed, str):
                names.add(parsed)
            else:
                addresses.add(parsed)
        return cls(frozenset(names), frozenset(addresses))

    def allows(self, host: str) -> bool:
        """Whether this Host name (as _host_name returns it) is allowed."""
        try:
            ip = _unmapped(ipaddress.ip_address(host))
        except ValueError:
            return host == _LOCALHOST or host in self.names
        return ip.is_loopback or ip in self.addresses


def _host_name(values: Sequence[str]) -> str | None:
    """The one Host field's host, lower-cased, without brackets or port; None when absent, repeated or malformed."""
    if len(values) != 1:
        return None
    field = _HOST_FIELD.fullmatch(values[0])
    if field is None:
        return None
    return (field.group("v6") or field.group("name")).lower()


def guard_host(values: Sequence[str], allowlist: HostAllowlist) -> Response | None:
    """DNS-rebinding defence, run on every request of every listener. None allows.

    values are the request's Host field values.
    - 400 bad_request when there is not exactly one Host or it is malformed (RFC 9112 3.2).
    - 421 bad_host when its host is not allowed: 421 Misdirected Request is
      RFC 9110's answer for a request this server is not configured to answer
      for its target's authority.
    """
    host = _host_name(values)
    if host is None:
        return Response.error(HTTPStatus.BAD_REQUEST, "bad_request")
    if not allowlist.allows(host):
        return Response.error(HTTPStatus.MISDIRECTED_REQUEST, "bad_host")
    return None


def _handler_class(
    router: Router, allowlist: HostAllowlist, log: Callable[[str], None]
) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        timeout = _SOCKET_TIMEOUT_S
        server_version = "klaude-api"
        sys_version = ""

        def log_message(self, format: str, *args: object) -> None:
            """Silenced: http.server's own lines carry the raw path and query."""

        def _handle(self) -> None:
            method = self.command
            refused = guard_host(self.headers.get_all("Host", []), allowlist)
            if refused is not None:
                self.close_connection = True
                self._send(method, _secured(refused), "-")
                return
            body = self._read_body(method)
            if isinstance(body, Response):
                self._send(method, _secured(body), "-")
                return
            parts = urlsplit(self.path)
            query: dict[str, str] = {}
            for key, value in parse_qsl(parts.query, keep_blank_values=True):
                query.setdefault(key, value)
            headers: dict[str, str] = {}
            for key, value in self.headers.items():
                headers.setdefault(key.lower(), value)
            request = Request(method, parts.path, query, headers, body)
            response, name = router.dispatch(request)
            self._send(method, response, name)

        def _read_body(self, method: str) -> bytes | Response:
            raw_length = self.headers.get("Content-Length")
            if raw_length is None:
                if method in SAFE_METHODS:
                    return b""
                return Response.error(HTTPStatus.LENGTH_REQUIRED, "length_required")
            if not (raw_length.isascii() and raw_length.isdigit()):
                self.close_connection = True
                return Response.error(HTTPStatus.BAD_REQUEST, "bad_request")
            length = int(raw_length)
            if length > MAX_BODY_BYTES:
                self.close_connection = True  # left unread
                return Response.error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "payload_too_large")
            return self.rfile.read(length)

        def _send(self, method: str, response: Response, name: str) -> None:
            self.send_response(response.status)
            self.send_header("Content-Type", response.content_type)
            self.send_header("Content-Length", str(len(response.body)))
            for key, value in response.headers:
                self.send_header(key, value)
            self.end_headers()
            if method != "HEAD":
                self.wfile.write(response.body)
            log(f"request {method} {name} {response.status.value}")

    for method in _METHODS:
        setattr(_Handler, f"do_{method}", _Handler._handle)
    return _Handler


class _DualStackServer(ThreadingHTTPServer):
    """An IPv6 listener that also takes IPv4 (as IPv4-mapped peers)."""

    address_family = socket.AF_INET6

    def server_bind(self) -> None:
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def make_server(
    router: Router, *, host: str, port: int, allowed_hosts: HostAllowlist, log: Callable[[str], None]
) -> ThreadingHTTPServer:
    """Every request is judged by guard_host(allowed_hosts) first. The
    handler reads at most MAX_BODY_BYTES, by Content-Length. A larger
    body -> 413 payload_too_large, left unread. A body without a length on an
    unsafe method -> 411 length_required.

    Each connection gets a 10 s socket timeout. The only log line is
    'request <METHOD> <route name> <status>'. Threads are daemon threads.
    """
    server_class = _DualStackServer if ":" in host else ThreadingHTTPServer
    server = server_class((host, port), _handler_class(router, allowed_hosts, log))
    server.daemon_threads = True
    return server


def _bind_all_interfaces(
    router: Router, port: int, allowed_hosts: HostAllowlist, log: Callable[[str], None]
) -> ThreadingHTTPServer:
    try:
        return make_server(router, host=_ALL_INTERFACES_V6, port=port, allowed_hosts=allowed_hosts, log=log)
    except OSError as exc:
        if exc.errno not in _NO_IPV6:
            raise
    return make_server(router, host=_ALL_INTERFACES_V4, port=port, allowed_hosts=allowed_hosts, log=log)


def serve(
    listeners: Sequence[tuple[Router, int]], *, allowed_hosts: HostAllowlist, log: Callable[[str], None]
) -> NoReturn:
    """Serves each (router, port) on every interface (IPv6 and IPv4; IPv4 alone
    without IPv6), each on its own daemon thread, every one judging Host by
    allowed_hosts,
    and blocks the calling thread forever (a signal handler ends it).

    Every listener is bound with make_server before any is served: an OSError
    from binding propagates with nothing served and every bound socket closed.
    Logs 'listening on port N' per listener.
    """
    servers: list[ThreadingHTTPServer] = []
    try:
        for router, port in listeners:
            servers.append(_bind_all_interfaces(router, port, allowed_hosts, log))
    except OSError:
        for server in servers:
            server.server_close()
        raise
    for server in servers:
        threading.Thread(target=server.serve_forever, name=f"http-{server.server_port}", daemon=True).start()
        log(f"listening on port {server.server_port}")
    forever = threading.Event()
    while True:
        forever.wait()
