"""The router (404, 405, params, headers) and the cross-site guard."""

from __future__ import annotations

import http.client
import socket
import threading
from contextlib import closing
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest

from klaude_api.web import (
    SECURITY_HEADERS,
    Request,
    Response,
    Route,
    Router,
    guard_loopback_host,
    guard_unsafe,
    make_server,
    serve,
)
from tests.api.listeners import listening_on_all_interfaces

if TYPE_CHECKING:
    from collections.abc import Mapping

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


# --- the loopback Host guard (DNS rebinding through a port-forward) ---------------


@pytest.mark.parametrize(
    "host", ["localhost", "localhost:8080", "LocalHost:8080", "127.0.0.1:8080", "127.0.0.2", "[::1]:8080"]
)
@pytest.mark.parametrize("peer", ["127.0.0.1", "::1", "::ffff:127.0.0.1"])
def test_a_loopback_peer_naming_a_loopback_host_is_allowed(peer: str, host: str) -> None:
    assert guard_loopback_host(peer, host) is None


@pytest.mark.parametrize(
    "host", ["rebind.attacker.example:8080", "rebind.attacker.example", "10.0.0.5:8080", "localhost.:8080", "", None]
)
def test_a_loopback_peer_naming_another_host_is_bad_host(host: str | None) -> None:
    response = guard_loopback_host("127.0.0.1", host)
    assert response is not None
    assert (response.status, response.body) == (HTTPStatus.FORBIDDEN, b'{"error":"bad_host"}')


def test_another_peer_is_not_judged_by_its_host() -> None:
    assert guard_loopback_host("10.1.2.3", "klaude.example.test") is None


@pytest.mark.parametrize(("method", "path"), [("GET", "/things/a"), ("POST", "/things/a/do")])
def test_a_rebinding_shaped_request_through_the_loopback_is_refused(method: str, path: str) -> None:
    """Origin == Host == the attacker's rebound name, on a GET and on a guarded POST."""
    lines: list[str] = []
    server = make_server(ROUTER, host="127.0.0.1", port=0, log=lines.append)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]

        def call(host: str) -> int:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                headers = {
                    "Host": host,
                    "Origin": f"http://{host}",
                    "Sec-Fetch-Site": "same-origin",
                    "Content-Type": "application/json",
                }
                conn.request(method, path, body=b"{}" if method == "POST" else None, headers=headers)
                return conn.getresponse().status
            finally:
                conn.close()

        assert call(f"rebind.attacker.example:{port}") == HTTPStatus.FORBIDDEN
        assert call(f"localhost:{port}") == HTTPStatus.OK
    finally:
        server.shutdown()
        server.server_close()


# --- serve -----------------------------------------------------------------------


def test_serve_binds_every_listener_before_serving_any() -> None:
    lines: list[str] = []
    with closing(socket.socket()) as free, closing(listening_on_all_interfaces()) as taken:
        free.bind(("0.0.0.0", 0))  # noqa: S104 - the address serve() binds
        free_port = free.getsockname()[1]
        free.close()
        with pytest.raises(OSError):  # noqa: PT011 - any bind failure
            serve([(ROUTER, free_port), (ROUTER, taken.getsockname()[1])], log=lines.append)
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
    threading.Thread(target=serve, args=([(ROUTER, port)],), kwargs={"log": lines.append}, daemon=True).start()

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
    # An IPv4 peer arrives IPv4-mapped; the loopback guard still knows it.
    assert status("127.0.0.1") == HTTPStatus.OK
