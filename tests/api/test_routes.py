"""The v1 API end to end on a real socket, with sign-in on and off, and no secret in its logs.

The server is the real one (make_server, the v1 routes, the service) over the
fake CLI on pipes (fake_claude.py) and a stub ready script that reports `login`
until the fake has written its credentials.
"""

from __future__ import annotations

import http.client
import json
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest

from klaude_api.process import LoginProcess, PipeLoginProcess
from klaude_api.routes import v1_routes
from klaude_api.service import LoginService
from klaude_api.setup_signal import SIGNAL_FILE, DirectorySetupSignal
from klaude_api.setup_status import ReadyScriptProbe, SetupCheckError, SetupStatus
from klaude_api.web import SECURITY_HEADERS, HostAllowlist, Request, Router, make_server
from tests.api.fake_claude import (
    EXPECTED_CODE,
    LOGIN_URL,
    SCREEN,
    SUCCESS,
    write_wrapper,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from pathlib import Path

READY_SH = """\
if [ -f "$CLAUDE_CONFIG_DIR/.credentials.json" ]; then exit 0; fi
echo login
exit 1
"""


@dataclass
class Server:
    port: int
    lines: list[str]
    home: Path
    signal_dir: Path

    @property
    def host(self) -> str:
        return f"127.0.0.1:{self.port}"

    def call(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            connection.request(method, path, body=body, headers=dict(headers or {}))
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def post_json(self, path: str, payload: object) -> tuple[int, dict[str, object]]:
        status, _, body = self.call(
            "POST",
            path,
            json.dumps(payload).encode(),
            {"Origin": f"http://{self.host}", "Content-Type": "application/json"},
        )
        return status, json.loads(body)

    def get_json(self, path: str) -> tuple[int, dict[str, object]]:
        status, _, body = self.call("GET", path)
        return status, json.loads(body)


def _serve(tmp_path: Path, *, sign_in: bool) -> Iterator[Server]:
    home = tmp_path / "home"
    home.mkdir()
    script = tmp_path / "ready.sh"
    script.write_text(READY_SH)
    wrapper = write_wrapper(tmp_path)
    lines: list[str] = []
    config = home / ".claude"
    probe = ReadyScriptProbe(script, claude_config_dir=config)

    def spawn() -> LoginProcess:
        return PipeLoginProcess.spawn(wrapper, claude_home=home, claude_config_dir=config)

    signal_dir = tmp_path / "setup-signal"
    signal_dir.mkdir()
    signal = DirectorySetupSignal(signal_dir, log=lines.append)
    service = LoginService(spawn=spawn, probe=probe, signal=signal, log=lines.append) if sign_in else None
    router = Router(v1_routes(probe, service))
    httpd = make_server(router, host="127.0.0.1", port=0, allowed_hosts=HostAllowlist(), log=lines.append)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield Server(httpd.server_address[1], lines, home, signal_dir)
    finally:
        if service is not None:
            service.shutdown()
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    yield from _serve(tmp_path, sign_in=True)


@pytest.fixture
def signed_off_server(tmp_path: Path) -> Iterator[Server]:
    """The server with sign-in off (the default): no service exists."""
    yield from _serve(tmp_path, sign_in=False)


class FakeProbe:
    def __init__(self) -> None:
        self.fail = False

    def check(self) -> SetupStatus:
        if self.fail:
            raise SetupCheckError("ready script exited 2")
        return SetupStatus(None)


# --- sign-in off: the routes do not exist --------------------------------------


def test_sign_in_off_registers_health_and_status_only() -> None:
    routes = v1_routes(FakeProbe(), None)
    assert [(r.method, r.template, r.name) for r in routes] == [
        ("GET", "/healthz", "healthz"),
        ("GET", "/api/v1/status", "status"),
    ]


def test_sign_in_off_status_has_no_login(signed_off_server: Server) -> None:
    assert signed_off_server.get_json("/api/v1/status") == (
        200,
        {"setup": {"ready": False, "next_step": "login"}},
    )
    assert signed_off_server.get_json("/healthz") == (200, {"status": "ok"})


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/"),
        ("GET", "/app.js"),
        ("GET", "/app.css"),
        ("POST", "/api/v1/login"),
        ("GET", "/api/v1/login/abc"),
        ("POST", "/api/v1/login/abc/code"),
    ],
)
def test_sign_in_off_answers_404_on_every_sign_in_path(signed_off_server: Server, method: str, path: str) -> None:
    status, _, body = signed_off_server.call(
        method,
        path,
        b"{}" if method == "POST" else None,
        {"Origin": f"http://{signed_off_server.host}", "Content-Type": "application/json"},
    )
    assert (status, json.loads(body)) == (404, {"error": "not_found"})
    assert not any(line.startswith("login ") for line in signed_off_server.lines)


@pytest.mark.parametrize("sign_in", [False, True])
def test_a_failing_setup_check_is_500(sign_in: bool) -> None:
    probe = FakeProbe()
    probe.fail = True
    signal = DirectorySetupSignal(None, log=lambda _: None)
    service = LoginService(spawn=_no_spawn, probe=probe, signal=signal, log=lambda _: None) if sign_in else None
    response, _ = Router(v1_routes(probe, service)).dispatch(Request("GET", "/api/v1/status", {}, {}, b""))
    assert (response.status, response.body) == (500, b'{"error":"setup_check_failed"}')


def _no_spawn() -> LoginProcess:
    raise AssertionError("no process is spawned")


# --- sign-in on -----------------------------------------------------------------


def test_a_sign_in_end_to_end(server: Server) -> None:
    status, headers, body = server.call("GET", "/")
    assert status == 200
    assert headers["Content-Type"].startswith("text/html")
    assert headers["Content-Security-Policy"] == dict(SECURITY_HEADERS)["Content-Security-Policy"]
    assert b'src="/app.js"' in body

    status, view = server.get_json("/api/v1/status")
    assert status == 200
    assert view["setup"] == {"ready": False, "next_step": "login"}
    assert view["login"] == {
        "attempt": None,
        "state": "idle",
        "reason": None,
        "exit_status": None,
        "detail": None,
        "expires_in_s": None,
    }

    status, view = server.post_json("/api/v1/login", {})
    assert status == 202
    attempt = view["attempt"]
    assert isinstance(attempt, str)
    status, again = server.post_json("/api/v1/login", {})
    assert status == 200
    assert again["attempt"] == attempt

    state = view["state"]
    if state == "starting":
        status, view = server.get_json(f"/api/v1/login/{attempt}?after=starting")
        assert status == 200
    assert view["state"] == "awaiting_code"
    assert view["url"] == LOGIN_URL
    assert isinstance(view["expires_in_s"], int)
    assert 0 < view["expires_in_s"] <= 600

    # The status route reports the attempt, never its link.
    status, reported = server.get_json("/api/v1/status")
    assert status == 200
    login = reported["login"]
    assert isinstance(login, dict)
    assert (login["attempt"], login["state"]) == (attempt, "awaiting_code")
    assert "url" not in login
    assert LOGIN_URL not in json.dumps(reported)

    status, refused = server.post_json(f"/api/v1/login/{attempt}/code", {"code": "abc"})
    assert (status, refused) == (400, {"error": "invalid_code"})
    status, view = server.get_json(f"/api/v1/login/{attempt}")
    assert (status, view["state"]) == (200, "awaiting_code")

    status, view = server.post_json(f"/api/v1/login/{attempt}/code", {"code": EXPECTED_CODE})
    assert (status, view["state"]) == (202, "submitting")
    assert view["url"] is None

    status, view = server.get_json(f"/api/v1/login/{attempt}?after=submitting")
    assert (status, view["state"]) == (200, "succeeded")
    assert view["exit_status"] == 0
    assert view["detail"] is None

    status, view = server.get_json("/api/v1/status")
    assert view["setup"] == {"ready": True, "next_step": None}

    status, refused = server.post_json("/api/v1/login", {})
    assert (status, refused) == (409, {"error": "already_logged_in"})

    # No secret in the log lines.
    assert server.lines
    for line in server.lines:
        for secret in (EXPECTED_CODE, LOGIN_URL, "oauth", SUCCESS, SCREEN.splitlines()[0]):
            assert secret not in line, line
        assert "{" not in line
        assert "?" not in line


def test_a_sign_in_signals_the_server_when_it_ends(server: Server) -> None:
    """Through the one file the server container's watch sees moved into place; nothing before the end."""
    status, view = server.post_json("/api/v1/login", {})
    attempt = view["attempt"]
    while view["state"] == "starting":
        status, view = server.get_json(f"/api/v1/login/{attempt}?after=starting")
    assert (status, view["state"]) == (200, "awaiting_code")
    assert list(server.signal_dir.iterdir()) == []
    server.post_json(f"/api/v1/login/{attempt}/code", {"code": EXPECTED_CODE})

    status, view = server.get_json(f"/api/v1/login/{attempt}?after=submitting")

    assert (status, view["state"]) == (200, "succeeded")
    assert [path.name for path in server.signal_dir.iterdir()] == [SIGNAL_FILE]


def test_a_sign_in_refused_because_signed_in_signals_the_server(server: Server) -> None:
    """The login is there and no attempt ended here, as after the API restarted before an attempt's end: the server may
    still be waiting, so a refused sign-in tells it to check again."""
    config = server.home / ".claude"
    config.mkdir()
    (config / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"refreshToken": "r"}}))

    status, refused = server.post_json("/api/v1/login", {})

    assert (status, refused) == (409, {"error": "already_logged_in"})
    assert [path.name for path in server.signal_dir.iterdir()] == [SIGNAL_FILE]


def test_guarded_requests_are_refused(server: Server) -> None:
    status, _, body = server.call("POST", "/api/v1/login", b"{}", {"Content-Type": "application/json"})
    assert (status, json.loads(body)) == (403, {"error": "bad_origin"})
    status, _, body = server.call(
        "POST",
        "/api/v1/login",
        b"{}",
        {"Origin": f"http://{server.host}", "Content-Type": "text/plain"},
    )
    assert (status, json.loads(body)) == (415, {"error": "json_required"})
    status, view = server.get_json("/api/v1/status")
    assert view["login"]["state"] == "idle"  # type: ignore[index]


def test_a_large_body_is_413(server: Server) -> None:
    status, headers, body = server.call(
        "POST",
        "/api/v1/login/abc/code",
        b"x" * 5000,
        {"Origin": f"http://{server.host}", "Content-Type": "application/json"},
    )
    assert (status, json.loads(body)) == (413, {"error": "payload_too_large"})
    assert "Content-Security-Policy" in headers


def test_bad_requests(server: Server) -> None:
    _, view = server.post_json("/api/v1/login", {})
    attempt = view["attempt"]
    assert server.get_json(f"/api/v1/login/{attempt}?after=bogus") == (
        400,
        {"error": "bad_request"},
    )
    assert server.get_json("/api/v1/login/nope") == (404, {"error": "unknown_attempt"})
    assert server.post_json(f"/api/v1/login/{attempt}/code", ["code"]) == (
        400,
        {"error": "bad_request"},
    )
    assert server.post_json(f"/api/v1/login/{attempt}/code", {"code": 1}) == (
        400,
        {"error": "bad_request"},
    )
    assert server.post_json("/api/v1/login/nope/code", {"code": EXPECTED_CODE}) == (
        404,
        {"error": "unknown_attempt"},
    )
    assert server.post_json("/api/v1/login", [1]) == (400, {"error": "bad_request"})


def test_healthz_and_static(server: Server) -> None:
    assert server.get_json("/healthz") == (200, {"status": "ok"})
    for path, content_type in (("/app.js", "text/javascript"), ("/app.css", "text/css")):
        status, headers, body = server.call("GET", path)
        assert status == 200
        assert headers["Content-Type"].startswith(content_type)
        assert body
    status, _, _ = server.call("GET", "/static/index.html")
    assert status == 404


def test_a_post_without_a_length_is_411(server: Server) -> None:
    connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    try:
        connection.putrequest("POST", "/api/v1/login")
        connection.putheader("Origin", f"http://{server.host}")
        connection.putheader("Content-Type", "application/json")
        connection.endheaders()
        response = connection.getresponse()
        assert response.status == 411
        assert json.loads(response.read()) == {"error": "length_required"}
    finally:
        connection.close()
