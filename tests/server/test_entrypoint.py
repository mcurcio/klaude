"""klaude-entrypoint, run inside the server image with a stub `claude` that records its calls."""

import json
import shlex
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

import pytest

from tests.server.conftest import CLAUDE_DIR, HOME, run, write_executable

pytestmark = pytest.mark.docker

WORKSPACE = "projects/work"
PREFIX = "test-server"
BASE_ENV = {"KLAUDE_WORKSPACE_DIR": WORKSPACE, "CLAUDE_REMOTE_CONTROL_SESSION_NAME_PREFIX": PREFIX}
CREDENTIALS = {"claudeAiOauth": {"accessToken": "a", "refreshToken": "r"}}
WAITING_FOR_LOGIN = "klaude-entrypoint: waiting for setup (next step: login)"
SETUP_COMPLETE = "klaude-entrypoint: setup complete"
REMOTE_CONTROL = ["remote-control", "--name", PREFIX]

# One recorded call of the stub: its working directory and its arguments.
type Call = tuple[str, list[str]]


def wait_until[T](probe: Callable[[], T | None], timeout: float) -> T | None:
    """Poll probe until it returns a value other than None, or the timeout passes."""
    deadline = time.monotonic() + timeout
    while True:
        value = probe()
        if value is not None or time.monotonic() >= deadline:
            return value
        time.sleep(0.1)


class Server:
    """A detached server container running the entrypoint, after an optional shell setup of its home."""

    def __init__(self, image: str, claude_dir: Path, env: Mapping[str, str], setup: str) -> None:
        self.name = f"klaude-server-test-{uuid.uuid4().hex[:12]}"
        command = ["docker", "run", "-d", "--name", self.name, "-v", f"{claude_dir}:{CLAUDE_DIR}:ro"]
        for name, value in env.items():
            command += ["-e", f"{name}={value}"]
        command += [image, "sh", "-c", f"set -e\n{setup}\nexec klaude-entrypoint"]
        subprocess.run(command, capture_output=True, text=True, timeout=60, check=True)

    def sh(self, script: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["docker", "exec", self.name, "sh", "-c", script], capture_output=True, text=True, timeout=60, check=False
        )

    def calls(self) -> list[Call]:
        log = self.sh(f"cat {HOME}/calls.log 2>/dev/null || true").stdout
        records = [json.loads(line) for line in log.splitlines()]
        return [(str(record["cwd"]), [str(arg) for arg in record["argv"]]) for record in records]

    def remote_control_call(self) -> Call | None:
        return next((call for call in self.calls() if call[1] == REMOTE_CONTROL), None)

    def logs(self) -> str:
        result = subprocess.run(["docker", "logs", self.name], capture_output=True, text=True, timeout=60, check=True)
        return result.stdout + result.stderr

    def running(self) -> bool:
        result = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", self.name],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        return result.stdout.strip() == "true"

    def read_json(self, path: str) -> object:
        return json.loads(self.sh(f"cat {path}").stdout)

    def remove(self) -> None:
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True, timeout=60, check=False)


type StartServer = Callable[..., Server]


@pytest.fixture
def start_server(server_image: str, stub_claude_dir: Path) -> Iterator[StartServer]:
    servers: list[Server] = []

    def start(env: Mapping[str, str] = BASE_ENV, setup: str = "") -> Server:
        server = Server(server_image, stub_claude_dir, env, setup)
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.remove()


def write_file(path: str, content: object) -> str:
    """Shell that writes content (JSON) to path the way Claude Code does: a temporary file renamed into place."""
    text = shlex.quote(json.dumps(content))
    return f'mkdir -p "$(dirname {path})" && printf %s {text} >{path}.tmp && mv {path}.tmp {path}'


def set_up_home(config: Mapping[str, object]) -> str:
    """Shell that leaves the home signed in with the given ~/.claude.json."""
    return (
        f"{write_file(f'{HOME}/.claude/.credentials.json', CREDENTIALS)}\n{write_file(f'{HOME}/.claude.json', config)}"
    )


def started(server: Server) -> Call:
    call = wait_until(server.remote_control_call, timeout=20)
    assert call is not None, server.logs()
    return call


def test_entrypoint_waits_for_setup_on_file_events(start_server: StartServer) -> None:
    server = start_server()
    assert wait_until(lambda: True if WAITING_FOR_LOGIN in server.logs() else None, timeout=20), server.logs()

    time.sleep(2)
    assert server.remote_control_call() is None
    assert server.running(), server.logs()

    signed_in = server.sh(write_file(f"{HOME}/.claude/.credentials.json", CREDENTIALS))
    assert signed_in.returncode == 0, signed_in.stderr
    time.sleep(1)
    assert server.remote_control_call() is None
    enabled = server.sh(
        f"jq '.remoteDialogSeen = true' {HOME}/.claude.json >{HOME}/.claude.json.tmp"
        f" && mv {HOME}/.claude.json.tmp {HOME}/.claude.json"
    )
    assert enabled.returncode == 0, enabled.stderr

    call = wait_until(server.remote_control_call, timeout=5)

    assert call == (f"{HOME}/{WORKSPACE}", REMOTE_CONTROL), server.logs()
    assert server.logs().count("waiting for setup") == 1
    assert SETUP_COMPLETE in server.logs()


def test_entrypoint_declares_trust_and_keeps_other_settings(start_server: StartServer) -> None:
    server = start_server(setup=set_up_home({"remoteDialogSeen": True, "keep": {"me": [1, 2]}}))

    started(server)

    assert server.read_json(f"{HOME}/.claude.json") == {
        "remoteDialogSeen": True,
        "keep": {"me": [1, 2]},
        "projects": {f"{HOME}/{WORKSPACE}": {"hasTrustDialogAccepted": True}},
    }
    assert server.sh(f"test -d {HOME}/{WORKSPACE}").returncode == 0


def test_entrypoint_leaves_an_already_trusted_config_untouched(start_server: StartServer) -> None:
    config = {"remoteDialogSeen": True, "projects": {f"{HOME}/{WORKSPACE}": {"hasTrustDialogAccepted": True}}}
    identity = f"stat -c '%i %Y' {HOME}/.claude.json"
    server = start_server(setup=f"{set_up_home(config)}\n{identity} >{HOME}/before")

    started(server)

    assert server.sh(f"cat {HOME}/.claude.json").stdout == json.dumps(config)
    assert server.sh(identity).stdout == server.sh(f"cat {HOME}/before").stdout


# A klaude-ready stand-in on the stub directory (first on the image's PATH): `login` until $HOME/fail exists,
# then the status that file holds.
STUB_READY = """#!/bin/sh
if [ -e "$HOME/fail" ]; then
    exit "$(cat "$HOME/fail")"
fi
echo login
exit 1
"""


def test_entrypoint_exits_with_a_ready_failure_at_start(server_image: str, stub_claude_dir: Path) -> None:
    write_executable(stub_claude_dir / "bin" / "klaude-ready", "#!/bin/sh\nexit 3\n")

    result = run(server_image, "klaude-entrypoint", env=BASE_ENV, volumes={stub_claude_dir: f"{CLAUDE_DIR}:ro"})

    assert result.returncode == 3, result.stdout + result.stderr
    assert "waiting for setup" not in result.stdout


def test_entrypoint_exits_with_a_ready_failure_while_waiting(start_server: StartServer, stub_claude_dir: Path) -> None:
    write_executable(stub_claude_dir / "bin" / "klaude-ready", STUB_READY)
    server = start_server()
    assert wait_until(lambda: True if WAITING_FOR_LOGIN in server.logs() else None, timeout=20), server.logs()

    assert server.sh(f"echo 4 >{HOME}/fail.tmp && mv {HOME}/fail.tmp {HOME}/fail").returncode == 0

    waited = subprocess.run(["docker", "wait", server.name], capture_output=True, text=True, timeout=20, check=True)
    assert waited.stdout.strip() == "4", server.logs()
    assert server.remote_control_call() is None


def test_entrypoint_registers_each_mcp_server(start_server: StartServer) -> None:
    servers = {
        "tools": {"type": "http", "url": "https://mcp.example.com/mcp", "headers": {"Authorization": "Bearer ${KEY}"}},
        "local": {"type": "stdio", "command": "tool", "args": ["--flag", "${OTHER}"]},
    }
    env = {**BASE_ENV, "KLAUDE_MCP_SERVERS": json.dumps(servers)}
    server = start_server(env=env, setup=set_up_home({"remoteDialogSeen": True}))

    started(server)

    *registrations, last = [argv for _, argv in server.calls()]
    assert last == REMOTE_CONTROL
    assert all(argv[0] == "mcp" and argv[2:4] == ["--scope", "user"] for argv in registrations), registrations
    # Each add-json argument parses back to the entry given, its ${...} references still literal.
    expected: list[tuple[str, str, object]] = []
    for name, entry in servers.items():
        expected += [("remove", name, None), ("add-json", name, entry)]
    assert [
        (argv[1], argv[4], json.loads(argv[5]) if argv[1] == "add-json" else None) for argv in registrations
    ] == expected


def test_entrypoint_gives_git_the_token_without_storing_it(start_server: StartServer) -> None:
    token = f"test-token-{uuid.uuid4().hex}"
    server = start_server(env={**BASE_ENV, "GH_TOKEN": token}, setup=set_up_home({"remoteDialogSeen": True}))
    started(server)

    helpers = server.sh("git config --global --get-regexp credential")
    filled = server.sh("printf 'protocol=https\\nhost=github.com\\n\\n' | git credential fill")

    assert "credential.https://github.com.helper" in helpers.stdout
    assert f"password={token}" in filled.stdout.splitlines()
    assert token not in server.sh(f"cat {HOME}/.gitconfig").stdout


def test_entrypoint_sets_no_git_helper_without_a_token(start_server: StartServer) -> None:
    server = start_server(setup=set_up_home({"remoteDialogSeen": True}))
    started(server)

    helpers = server.sh("git config --global --get-regexp credential")

    assert helpers.stdout == ""


INVALID_ENV = {
    "prefix unset": ({"KLAUDE_WORKSPACE_DIR": WORKSPACE}, "CLAUDE_REMOTE_CONTROL_SESSION_NAME_PREFIX"),
    "prefix empty": ({**BASE_ENV, "CLAUDE_REMOTE_CONTROL_SESSION_NAME_PREFIX": ""}, "CLAUDE_REMOTE_CONTROL_SESSION"),
    "workspace unset": ({"CLAUDE_REMOTE_CONTROL_SESSION_NAME_PREFIX": PREFIX}, "KLAUDE_WORKSPACE_DIR"),
    "workspace escapes home": ({**BASE_ENV, "KLAUDE_WORKSPACE_DIR": "../x"}, "KLAUDE_WORKSPACE_DIR"),
    "mcp servers a list": ({**BASE_ENV, "KLAUDE_MCP_SERVERS": "[]"}, "KLAUDE_MCP_SERVERS"),
    "mcp servers not json": ({**BASE_ENV, "KLAUDE_MCP_SERVERS": "{"}, "KLAUDE_MCP_SERVERS"),
}


@pytest.mark.parametrize(("env", "variable"), INVALID_ENV.values(), ids=INVALID_ENV.keys())
def test_entrypoint_refuses_an_invalid_environment(
    server_image: str, stub_claude_dir: Path, env: dict[str, str], variable: str
) -> None:
    result = run(server_image, "klaude-entrypoint", env=env, volumes={stub_claude_dir: f"{CLAUDE_DIR}:ro"})

    assert result.returncode == 2, result.stderr
    assert variable in result.stderr
