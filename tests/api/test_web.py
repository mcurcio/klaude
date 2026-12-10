"""The router (404, 405, params, headers), the cross-site guard and the Host allowlist."""

from __future__ import annotations

import http.client
import ipaddress
import socket
import threading
from contextlib import closing
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest

from klaude_api.web import (
    SECURITY_HEADERS,
    HostAllowlist,
    Request,
    Response,
    Route,
    Router,
    guard_host,
    guard_unsafe,
    make_server,
    serve,
)
from tests.api.listeners import listening_on_all_interfaces

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

HOST = "klaude.example.test"
SAME_ORIGIN = {
    "host": HOST,
    "origin": f"https://{HOST}",
    "content-type": "application/json; charset=utf-8",
    "sec-fetch-site": "same-origin",
}


def request(method: str, path: str, headers: Mapping[str, str] | None = None, body: bytes = b"") -> Request:
    return Request(method, path, {}, dict(headers or {}), body)


def echo(req: Request) -> Response:
    return Response.json(HTTPStatus.OK, {"params": dict(req.params)})


def boom(_req: Request) -> Response:
    raise RuntimeError("a secret message")


ROUTER = Router(
    [
        Route("GET", "/things/{thing}", echo, "thing_get"),
        Route("POST", "/things/{thing}/do", echo, "thing_do"),
        Route("GET", "/boom", boom, "boom"),
        Route("GET", "/", echo, "index"),
    ]
)


def header(response: Response, name: str) -> str | None:
    return next((v for k, v in response.headers if k.lower() == name.lower()), None)


def assert_secured(response: Response) -> None:
    for name, value in SECURITY_HEADERS:
        assert header(response, name) == value


# --- the router --------------------------------------------------------------


def test_an_unknown_path_is_404_with_the_security_headers() -> None:
    response, name = ROUTER.dispatch(request("GET", "/nowhere"))
    assert response.status is HTTPStatus.NOT_FOUND
    assert response.body == b'{"error":"not_found"}'
    assert name == "-"
    assert_secured(response)


def test_a_wrong_method_is_405_with_allow() -> None:
    response, _ = ROUTER.dispatch(request("DELETE", "/things/a1", SAME_ORIGIN))
    assert response.status is HTTPStatus.METHOD_NOT_ALLOWED
    assert header(response, "Allow") == "GET, HEAD"
    assert_secured(response)


def test_path_params_reach_the_handler() -> None:
    response, name = ROUTER.dispatch(request("GET", "/things/a-B_9"))
    assert response.status is HTTPStatus.OK
    assert response.body == b'{"params":{"thing":"a-B_9"}}'
    assert name == "thing_get"
    assert_secured(response)


@pytest.mark.parametrize("path", ["/things/a.b", "/things/" + "a" * 65, "/things/", "/things/a/b"])
def test_a_param_outside_its_alphabet_does_not_match(path: str) -> None:
    response, _ = ROUTER.dispatch(request("GET", path))
    assert response.status is HTTPStatus.NOT_FOUND


def test_head_is_answered_by_the_get_route() -> None:
    response, name = ROUTER.dispatch(request("HEAD", "/things/x"))
    assert response.status is HTTPStatus.OK
    assert name == "thing_get"


def test_a_handler_exception_is_500_without_its_message(capsys: pytest.CaptureFixture[str]) -> None:
    response, name = ROUTER.dispatch(request("GET", "/boom"))
    assert response.status is HTTPStatus.INTERNAL_SERVER_ERROR
    assert response.body == b'{"error":"internal_error"}'
    assert name == "boom"
    assert_secured(response)
    logged = capsys.readouterr().err
    assert "RuntimeError" in logged
    assert "secret" not in logged


def test_a_duplicate_route_is_refused() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        Router([Route("GET", "/a", echo, "a"), Route("GET", "/a", echo, "a2")])


@pytest.mark.parametrize("template", ["a", "/a/{b", "/a/{}", "/a/{1x}", "/a//b", "/a/{x}/{x}"])
def test_a_malformed_template_is_refused(template: str) -> None:
    with pytest.raises(ValueError, match="route template"):
        Router([Route("GET", template, echo, "bad")])


# --- the cross-site guard -----------------------------------------------------


def test_same_origin_json_is_allowed() -> None:
    assert guard_unsafe(request("POST", "/x", SAME_ORIGIN)) is None


def test_no_sec_fetch_site_is_allowed() -> None:
    headers = {k: v for k, v in SAME_ORIGIN.items() if k != "sec-fetch-site"}
    assert guard_unsafe(request("POST", "/x", headers)) is None


def refused(headers: Mapping[str, str]) -> tuple[HTTPStatus, bytes]:
    response = guard_unsafe(request("POST", "/x", headers))
    assert response is not None
    return response.status, response.body


def test_no_origin_is_bad_origin() -> None:
    headers = {k: v for k, v in SAME_ORIGIN.items() if k != "origin"}
    assert refused(headers) == (HTTPStatus.FORBIDDEN, b'{"error":"bad_origin"}')


@pytest.mark.parametrize("origin", ["https://evil.example", "https://klaude.example.test:8443", "null"])
def test_another_origin_host_is_bad_origin(origin: str) -> None:
    assert refused({**SAME_ORIGIN, "origin": origin}) == (
        HTTPStatus.FORBIDDEN,
        b'{"error":"bad_origin"}',
    )


@pytest.mark.parametrize("site", ["cross-site", "same-site", "none"])
def test_sec_fetch_site_other_than_same_origin_is_cross_site(site: str) -> None:
    assert refused({**SAME_ORIGIN, "sec-fetch-site": site}) == (
        HTTPStatus.FORBIDDEN,
        b'{"error":"cross_site"}',
    )


@pytest.mark.parametrize("ctype", ["text/plain", "application/x-www-form-urlencoded", ""])
def test_a_non_json_body_is_415(ctype: str) -> None:
    assert refused({**SAME_ORIGIN, "content-type": ctype}) == (
        HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
        b'{"error":"json_required"}',
    )


def test_the_router_guards_unsafe_methods_before_the_handler() -> None:
    response, name = ROUTER.dispatch(request("POST", "/things/a/do", {"host": HOST}))
    assert response.status is HTTPStatus.FORBIDDEN
    assert name == "thing_do"
    assert_secured(response)
    allowed, _ = ROUTER.dispatch(request("POST", "/things/a/do", SAME_ORIGIN))
    assert allowed.status is HTTPStatus.OK


def test_a_get_is_never_guarded() -> None:
    response, _ = ROUTER.dispatch(
        request("GET", "/things/a", {"sec-fetch-site": "cross-site", "content-type": "text/plain"})
    )
    assert response.status is HTTPStatus.OK


# --- the Host allowlist (DNS rebinding) ---------------------------------------------

# As the chart sets it: the pod's IPs, the Service's names, an installer's name.
POD_IPS = ["10.244.0.7", "fd00::7"]
SERVICE_NAMES = ["klaude", "klaude.ns", "klaude.ns.svc", "klaude.ns.svc.cluster.local"]
ALLOWED = HostAllowlist.of([*POD_IPS, *SERVICE_NAMES, "Klaude.Example.Test"])


def allowed_forms() -> list[str]:
    """Every allowed host, with and without a port."""
    hosts = ["localhost", "LocalHost", "127.0.0.1", "127.0.0.2", "[::1]", "[::ffff:127.0.0.1]"]
    hosts += ["10.244.0.7", "[fd00::7]", "[FD00:0:0::7]", "[::ffff:10.244.0.7]"]
    hosts += [*SERVICE_NAMES, "KLAUDE.NS.SVC", "klaude.example.test"]
    return [form for host in hosts for form in (host, f"{host}:8080", f"{host}:80")]


@pytest.mark.parametrize("host", allowed_forms())
def test_an_allowed_host_passes(host: str) -> None:
    assert guard_host([host], ALLOWED) is None


@pytest.mark.parametrize(
    "host",
    [
        "rebind.attacker.example",
        "rebind.attacker.example:8080",
        "klaude.ns.svc.attacker.example",
        "x.klaude.ns.svc",
        "klaude.other",
        "localhost.",
        "localhost.:8080",
        "klaude.ns.svc.cluster.local.",
        "10.0.0.5:8080",
        "10.244.0.70",
        "[fd00::8]:8080",
    ],
)
def test_a_host_on_no_list_is_misdirected(host: str) -> None:
    response = guard_host([host], ALLOWED)
    assert response is not None
    assert (response.status, response.body) == (HTTPStatus.MISDIRECTED_REQUEST, b'{"error":"bad_host"}')


@pytest.mark.parametrize(
    "values",
    [
        [],
        [""],
        ["localhost", "localhost"],
        ["localhost", "rebind.attacker.example"],
        ["rebind.attacker.example@localhost"],
        ["localhost/x"],
        ["localhost:"],
        ["localhost:123456"],
        ["localhost:http"],
        ["[::1"],
        ["::1"],
        ["[fe80::1%eth0]"],
        [" localhost"],
    ],
)
def test_no_single_well_formed_host_is_a_bad_request(values: list[str]) -> None:
    response = guard_host(values, ALLOWED)
    assert response is not None
    assert (response.status, response.body) == (HTTPStatus.BAD_REQUEST, b'{"error":"bad_request"}')


def test_an_empty_allowlist_still_allows_loopback() -> None:
    assert guard_host(["localhost:8080"], HostAllowlist()) is None
    assert guard_host(["[::1]:8080"], HostAllowlist()) is None
    assert guard_host(["klaude"], HostAllowlist()) is not None


@pytest.mark.parametrize(
    "entry", ["", "a:80", "[::1]", "-a", "a-", "a..b", ".a", "a_b", "a b", "x" * 64, ("a." * 127) + "a", "*.a"]
)
def test_a_malformed_entry_is_refused(entry: str) -> None:
    with pytest.raises(ValueError, match="not an IP address or a DNS name") as raised:
        HostAllowlist.entry(entry)
    if len(entry) > 2:
        assert entry not in str(raised.value)


def test_entries_are_normalized() -> None:
    assert HostAllowlist.of(["A.B", "FD00::0:7", "::ffff:10.0.0.1"]) == HostAllowlist(
        frozenset({"a.b"}), frozenset({ipaddress.ip_address("fd00::7"), ipaddress.ip_address("10.0.0.1")})
    )


def call(port: int, method: str, path: str, hosts: list[str]) -> int:
    """One request to 127.0.0.1:port with exactly these Host fields; its status."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.putrequest(method, path, skip_host=True)
        for host in hosts:
            conn.putheader("Host", host)
        conn.putheader("Origin", f"http://{hosts[0]}" if hosts else "http://localhost")
        conn.putheader("Sec-Fetch-Site", "same-origin")
        conn.putheader("Content-Type", "application/json")
        body = b"{}" if method == "POST" else b""
        conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        return conn.getresponse().status
    finally:
        conn.close()


@pytest.fixture
def served_port() -> Iterator[int]:
    """The router on a real socket, judging Host by ALLOWED."""
    lines: list[str] = []
    server = make_server(ROUTER, host="127.0.0.1", port=0, allowed_hosts=ALLOWED, log=lines.append)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(("method", "path"), [("GET", "/things/a"), ("POST", "/things/a/do")])
def test_a_rebinding_request_is_refused_on_a_real_socket(served_port: int, method: str, path: str) -> None:
    """Origin == Host == the attacker's rebound name, on a GET and on a guarded POST, from any peer."""
    port = served_port
    assert call(port, method, path, [f"rebind.attacker.example:{port}"]) == HTTPStatus.MISDIRECTED_REQUEST
    assert call(port, method, path, [f"localhost:{port}"]) == HTTPStatus.OK
    assert call(port, method, path, [f"klaude.ns.svc:{port}"]) == HTTPStatus.OK
    # The kubelet's probe and a PodMonitor's scrape name the pod's IP.
    assert call(port, method, path, [f"10.244.0.7:{port}"]) == HTTPStatus.OK
    assert call(port, method, path, [f"[fd00::7]:{port}"]) == HTTPStatus.OK


def test_two_host_fields_are_a_bad_request_on_a_real_socket(served_port: int) -> None:
    assert call(served_port, "GET", "/things/a", ["localhost", "rebind.attacker.example"]) == HTTPStatus.BAD_REQUEST
    assert call(served_port, "GET", "/things/a", []) == HTTPStatus.BAD_REQUEST


# --- serve -----------------------------------------------------------------------


def test_serve_binds_every_listener_before_serving_any() -> None:
    lines: list[str] = []
    with closing(socket.socket()) as free, closing(listening_on_all_interfaces()) as taken:
        free.bind(("0.0.0.0", 0))  # noqa: S104 - the address serve() binds
        free_port = free.getsockname()[1]
        free.close()
        with pytest.raises(OSError):  # noqa: PT011 - any bind failure
            serve(
                [(ROUTER, free_port), (ROUTER, taken.getsockname()[1])],
                allowed_hosts=HostAllowlist(),
                log=lines.append,
            )
    assert lines == []
    # The first listener's socket was closed again: its port binds.
    with closing(listening_on_all_interfaces(free_port)):
        pass


@pytest.mark.skipif(not socket.has_ipv6, reason="no IPv6 on this host")
def test_serve_answers_on_ipv6_and_ipv4() -> None:
    """The kubelet probes the pod's primary IP, IPv6 on an IPv6-only or IPv6-first cluster."""
    with closing(socket.socket()) as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    lines: list[str] = []
    threading.Thread(
        target=serve,
        args=([(ROUTER, port)],),
        kwargs={"allowed_hosts": HostAllowlist(), "log": lines.append},
        daemon=True,
    ).start()

    def status(address: str) -> int:
        for _ in range(50):
            try:
                conn = http.client.HTTPConnection(address, port, timeout=5)
                conn.request("GET", "/things/a", headers={"Host": f"localhost:{port}"})
                return conn.getresponse().status
            except ConnectionRefusedError:
                threading.Event().wait(0.1)
            finally:
                conn.close()
        return 0

    assert status("::1") == HTTPStatus.OK
    # An IPv4 peer arrives IPv4-mapped.
    assert status("127.0.0.1") == HTTPStatus.OK
