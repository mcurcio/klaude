"""The entry point: isolation first, then settings, the sign-in service only when enabled, two listeners, SIGTERM."""

from __future__ import annotations

import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, NoReturn

import pytest

import klaude_api.__main__ as entry
from klaude_api import (
    ENV_ALLOWED_HOSTS,
    ENV_CLAUDE_BIN,
    ENV_CLAUDE_CONFIG_DIR,
    ENV_CLAUDE_HOME,
    ENV_METRICS_PORT,
    ENV_POD_IPS,
    ENV_PORT,
    ENV_READY_SCRIPT,
    ENV_REPOSITORY_STATUS_DIR,
    ENV_SETUP_SIGNAL_DIR,
    ENV_SIGN_IN,
    ENV_SIGN_IN_EMAIL,
)
from klaude_api.__main__ import InterpreterNotIsolated, main, require_isolated
from klaude_api.process import PipeLoginProcess
from klaude_api.service import LoginService
from klaude_api.setup_signal import SIGNAL_FILE
from klaude_api.web import Request, Router
from tests.api.fake_claude import CHILD_RECORD, login_url, write_wrapper
from tests.api.listeners import listening_on_all_interfaces

if TYPE_CHECKING:
    from pathlib import Path

WAIT_S = 10.0


@dataclass(frozen=True)
class Flags:
    isolated: int = 1
    no_user_site: int = 1
    safe_path: bool = True


class Untouchable(Mapping[str, str]):
    """An environment that fails the test when read."""

    def __getitem__(self, key: str) -> str:
        raise AssertionError(f"read {key}")

    def __iter__(self) -> Iterator[str]:
        raise AssertionError("iterated")

    def __len__(self) -> int:
        raise AssertionError("measured")


def free_port() -> int:
    with closing(socket.socket()) as sock:
        sock.bind(("0.0.0.0", 0))  # noqa: S104 - the port serve() will bind
        port: int = sock.getsockname()[1]
        return port


def environ_for(tmp_path: Path, *, port: int = 8080, metrics_port: int = 9090) -> dict[str, str]:
    script = tmp_path / "ready.sh"
    script.write_text("echo login\nexit 1\n")
    return {
        ENV_PORT: str(port),
        ENV_METRICS_PORT: str(metrics_port),
        ENV_READY_SCRIPT: str(script),
        ENV_CLAUDE_HOME: str(tmp_path),
        ENV_CLAUDE_CONFIG_DIR: str(tmp_path / ".claude"),
    }


@pytest.fixture
def restore_sigterm() -> Iterator[None]:
    """main() installs a SIGTERM handler in this process; put the old one back."""
    before = signal.getsignal(signal.SIGTERM)
    yield
    signal.signal(signal.SIGTERM, before)


Listeners = list[tuple[Router, int]]


def serve_then_sigterm(served: Listeners) -> object:
    """A stand-in for web.serve: records the listeners, then delivers SIGTERM to this process."""

    def fake_serve(listeners: Sequence[tuple[Router, int]], *, allowed_hosts: object, log: object) -> NoReturn:
        served.extend(listeners)
        os.kill(os.getpid(), signal.SIGTERM)
        raise AssertionError("SIGTERM did not end main()")

    return fake_serve


def post_login(router: Router) -> HTTPStatus:
    headers = {"host": "x.test", "origin": "http://x.test", "content-type": "application/json"}
    response, _ = router.dispatch(Request("POST", "/api/v1/login", {}, headers, b"{}"))
    return response.status


# --- isolation --------------------------------------------------------------------


@pytest.mark.parametrize(
    "flags",
    [Flags(isolated=0), Flags(no_user_site=0), Flags(safe_path=False), Flags(0, 0, False)],
)
def test_require_isolated_refuses(flags: Flags) -> None:
    with pytest.raises(InterpreterNotIsolated):
        require_isolated(flags)


def test_require_isolated_accepts_python_dash_i() -> None:
    require_isolated(Flags(1, 1, True))


def test_main_exits_2_before_reading_settings(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        main(environ=Untouchable(), flags=Flags(isolated=0))
    assert exited.value.code == 2
    assert "python -I" in capsys.readouterr().err


def test_main_exits_2_on_bad_settings(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        main(environ={ENV_PORT: "not-a-port"}, flags=Flags())
    assert exited.value.code == 2
    err = capsys.readouterr().err
    assert ENV_PORT in err
    assert "not-a-port" not in err


# --- sign-in off and on -------------------------------------------------------------


@pytest.mark.usefixtures("restore_sigterm")
def test_sign_in_off_builds_no_service_and_sigterm_exits_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def forbidden(*_args: object, **_kwargs: object) -> NoReturn:
        raise AssertionError("no sign-in machinery may exist with sign-in off")

    monkeypatch.setattr("klaude_api.__main__.LoginService", forbidden)
    monkeypatch.setattr(PipeLoginProcess, "spawn", forbidden)
    served: Listeners = []
    monkeypatch.setattr(entry, "serve", serve_then_sigterm(served))

    with pytest.raises(SystemExit) as exited:
        main(environ=environ_for(tmp_path), flags=Flags())

    assert exited.value.code == 0
    assert [port for _, port in served] == [8080, 9090]
    assert post_login(served[0][0]) is HTTPStatus.NOT_FOUND
    assert "sign-in disabled" in capsys.readouterr().err


@pytest.mark.usefixtures("restore_sigterm")
def test_sign_in_on_builds_the_service_and_sigterm_shuts_it_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    shutdowns: list[object] = []
    real_shutdown = LoginService.shutdown

    def counting_shutdown(service: LoginService) -> None:
        shutdowns.append(service)
        real_shutdown(service)

    monkeypatch.setattr(LoginService, "shutdown", counting_shutdown)
    served: Listeners = []
    monkeypatch.setattr(entry, "serve", serve_then_sigterm(served))
    environ = {**environ_for(tmp_path), ENV_SIGN_IN: "true", ENV_CLAUDE_BIN: "/bin/false"}

    with pytest.raises(SystemExit) as exited:
        main(environ=environ, flags=Flags())

    assert exited.value.code == 0
    assert len(shutdowns) == 1
    # The route exists: the guard passes and the stub ready script reports `login`, so a sign-in starts.
    assert post_login(served[0][0]) is HTTPStatus.ACCEPTED
    assert "sign-in enabled" in capsys.readouterr().err


@pytest.mark.usefixtures("restore_sigterm")
def test_sign_in_on_signals_the_server_once_before_serving(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A restart may have cut short an attempt whose CLI had already written the login: the server is told to check
    again before the first request is served."""
    signal_dir = tmp_path / "setup-signal"
    signal_dir.mkdir()
    seen_at_serve: list[list[str]] = []

    def fake_serve(_listeners: object, *, allowed_hosts: object, log: object) -> NoReturn:
        seen_at_serve.append([path.name for path in signal_dir.iterdir()])
        os.kill(os.getpid(), signal.SIGTERM)
        raise AssertionError("SIGTERM did not end main()")

    monkeypatch.setattr(entry, "serve", fake_serve)
    environ = {
        **environ_for(tmp_path),
        ENV_SIGN_IN: "true",
        ENV_CLAUDE_BIN: "/bin/false",
        ENV_SETUP_SIGNAL_DIR: str(signal_dir),
    }

    with pytest.raises(SystemExit):
        main(environ=environ, flags=Flags())

    assert seen_at_serve == [[SIGNAL_FILE]]


def test_the_email_reaches_the_link_and_nothing_else(tmp_path: Path) -> None:
    """The real server process: the address is an argument of the CLI and in the link, never in a log line, a status,
    a metric, the page or an error's detail."""
    email = "someone@example.com"
    port, metrics_port = free_port(), free_port()
    signal_dir = tmp_path / "setup-signal"
    signal_dir.mkdir()
    environ = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        **environ_for(tmp_path, port=port, metrics_port=metrics_port),
        ENV_SIGN_IN: "true",
        ENV_SIGN_IN_EMAIL: email,
        ENV_CLAUDE_BIN: str(write_wrapper(tmp_path)),
        ENV_SETUP_SIGNAL_DIR: str(signal_dir),
    }
    log = tmp_path / "log"
    with log.open("w") as stderr:
        process = subprocess.Popen(
            [sys.executable, "-I", "-u", "-m", "klaude_api"], env=environ, cwd="/", stdout=stderr, stderr=stderr
        )
    try:
        end = time.monotonic() + WAIT_S
        while log.read_text().count("listening on port") < 2:
            assert process.poll() is None, log.read_text()
            assert time.monotonic() < end, log.read_text()
            time.sleep(0.05)

        view = post(port, "/api/v1/login", {})
        attempt = view["attempt"]
        while view["state"] == "starting":
            view = json.loads(get(port, f"/api/v1/login/{attempt}?after=starting")[1])
        assert view["state"] == "awaiting_code"
        assert view["url"] == login_url(email)
        assert json.loads((tmp_path / CHILD_RECORD).read_text())["argv"] == ["auth", "login", "--email", email]

        seen = [get(port, "/api/v1/status")[1]]
        assert json.loads(seen[0])["login"]["state"] == "awaiting_code"
        post(port, f"/api/v1/login/{attempt}/code", {"code": "refused#code"})
        while view["state"] != "failed":
            view = json.loads(get(port, f"/api/v1/login/{attempt}?after={view['state']}")[1])
        assert "invalid_grant" in view["detail"]
        # A failed sign-in is signalled to the server too: the CLI may have changed the login before it failed.
        assert [path.name for path in signal_dir.iterdir()] == [SIGNAL_FILE]
        seen += [json.dumps(view), get(port, "/api/v1/status")[1], get(metrics_port, "/metrics")[1]]
        seen += [get(port, path)[1] for path in ("/", "/app.js")]
    finally:
        process.terminate()
        process.wait(WAIT_S)
    for text in (*seen, log.read_text()):
        assert "someone" not in text
        assert "login_hint" not in text


@pytest.mark.usefixtures("restore_sigterm")
def test_a_port_in_use_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with closing(listening_on_all_interfaces()) as taken:
        environ = environ_for(tmp_path, port=free_port(), metrics_port=taken.getsockname()[1])
        with pytest.raises(SystemExit) as exited:
            main(environ=environ, flags=Flags())
    assert exited.value.code == 2
    err = capsys.readouterr().err
    assert "cannot listen (OSError)" in err
    assert "listening" not in err


# --- the real process -----------------------------------------------------------------


def get(port: int, path: str, host: str | None = None) -> tuple[int, str]:
    """GET 127.0.0.1:port/path, naming host (default 127.0.0.1:port) as the Host."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=WAIT_S)
    try:
        connection.request("GET", path, headers={} if host is None else {"Host": host})
        response = connection.getresponse()
        return response.status, response.read().decode()
    finally:
        connection.close()


def post(port: int, path: str, payload: object) -> dict[str, Any]:
    """POST a JSON body to 127.0.0.1:port/path as the page does; the JSON answer."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=WAIT_S)
    try:
        headers = {"Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json"}
        connection.request("POST", path, body=json.dumps(payload), headers=headers)
        answer: dict[str, Any] = json.loads(connection.getresponse().read())
        return answer
    finally:
        connection.close()


def test_python_dash_i_serves_both_ports_and_exits_0_on_sigterm(tmp_path: Path) -> None:
    port, metrics_port = free_port(), free_port()
    environ = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        **environ_for(tmp_path, port=port, metrics_port=metrics_port),
        # As the chart sets them: the pod's IPs (downward API) and the Service's names.
        ENV_POD_IPS: "192.0.2.7,2001:db8::7",
        ENV_ALLOWED_HOSTS: "klaude,klaude.ns.svc",
        ENV_REPOSITORY_STATUS_DIR: str(tmp_path),
    }
    (tmp_path / "app.json").write_text('{"ready": true, "kept": 2}')
    process = subprocess.Popen(
        [sys.executable, "-I", "-u", "-m", "klaude_api"],
        env=environ,
        cwd="/",
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stderr is not None
        listening = 0
        lines: list[str] = []
        while listening < 2:
            line = process.stderr.readline()
            assert line, f"the server ended before listening: {lines}"
            lines.append(line)
            listening += "listening on port" in line
        assert any("sign-in disabled" in line for line in lines)

        assert get(port, "/healthz") == (200, '{"status":"ok"}')
        assert get(port, "/")[0] == 404
        status, text = get(metrics_port, "/metrics")
        assert status == 200
        assert 'klaude_setup_ready{next_step="login"} 0\n' in text
        assert "klaude_setup_check_success 1\n" in text
        assert 'klaude_repository_ready{repository="app"} 1\n' in text
        assert 'klaude_kept_sessions{repository="app"} 2\n' in text
        assert get(metrics_port, "/healthz")[0] == 404

        # The kubelet's probes and a PodMonitor's scrape name the pod's IP; a client of the Service names it.
        assert get(port, "/healthz", f"192.0.2.7:{port}")[0] == 200
        assert get(port, "/healthz", f"[2001:db8::7]:{port}")[0] == 200
        assert get(metrics_port, "/metrics", f"192.0.2.7:{metrics_port}")[0] == 200
        assert get(port, "/api/v1/status", "klaude.ns.svc")[0] == 200
        # A DNS-rebinding page names itself, on either listener.
        assert get(port, "/api/v1/status", f"rebind.attacker.example:{port}") == (421, '{"error":"bad_host"}')
        assert get(metrics_port, "/metrics", f"rebind.attacker.example:{metrics_port}")[0] == 421

        process.send_signal(signal.SIGTERM)
        assert process.wait(WAIT_S) == 0
    finally:
        process.kill()
        process.wait(WAIT_S)
        if process.stderr is not None:
            process.stderr.close()
