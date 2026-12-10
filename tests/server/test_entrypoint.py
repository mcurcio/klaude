"""klaude-entrypoint, run inside the server image with a stub `claude` that records its calls."""

import io
import json
import shlex
import subprocess
import tarfile
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path

import pytest

from tests.server.conftest import CLAUDE_DIR, CONFIG_DIR, HOME, run, write_executable

pytestmark = pytest.mark.docker

WORKSPACE = "projects/work"
PREFIX = "test-server"
BASE_ENV = {"KLAUDE_WORKSPACE_DIR": WORKSPACE, "CLAUDE_REMOTE_CONTROL_SESSION_NAME_PREFIX": PREFIX}
CREDENTIALS = {"claudeAiOauth": {"accessToken": "a", "refreshToken": "r"}}
WAITING_FOR_LOGIN = "klaude-entrypoint: waiting for setup (next step: login)"
SETUP_COMPLETE = "klaude-entrypoint: setup complete"
REMOTE_CONTROL = ["remote-control", "--name", PREFIX]
CONFIG = f"{CONFIG_DIR}/.claude.json"
# What Claude Code saves when someone accepts its two prompts: workspace trust and "Enable Remote Control?".
TRUSTED = {f"{HOME}/{WORKSPACE}": {"hasTrustDialogAccepted": True}}
ANSWERED = {"remoteDialogSeen": True, "projects": TRUSTED}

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

    def __init__(
        self, image: str, claude_dir: Path, env: Mapping[str, str], setup: str, extra: Sequence[str] = ()
    ) -> None:
        self.name = f"klaude-server-test-{uuid.uuid4().hex[:12]}"
        command = ["docker", "run", "-d", "--name", self.name, "-v", f"{claude_dir}:{CLAUDE_DIR}:ro", *extra]
        for name, value in env.items():
            command += ["-e", f"{name}={value}"]
        command += [image, "sh", "-c", f"set -e\n{setup}\nexec klaude-entrypoint"]
        subprocess.run(command, capture_output=True, text=True, timeout=60, check=True)

    def sh(self, script: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["docker", "exec", self.name, "sh", "-c", script], capture_output=True, text=True, timeout=60, check=False
        )

    def server_env(self) -> dict[str, str]:
        """The environment of the running `claude remote-control` (the stub's `sleep 3600`), as its sessions get it."""
        find = (
            'for p in /proc/[0-9]*; do [ "$(tr "\\0" " " < "$p/cmdline" 2>/dev/null)" = "sleep 3600 " ] '
            '&& cat "$p/environ" && exit 0; done; exit 1'
        )
        result = self.sh(find)
        assert result.returncode == 0, "no remote-control process"
        return dict(entry.split("=", 1) for entry in result.stdout.split("\0") if entry)

    def sh_as_server(self, script: str) -> subprocess.CompletedProcess[str]:
        """Runs script with the server's environment, as a session's git would."""
        command = ["docker", "exec"]
        for name, value in self.server_env().items():
            command += ["-e", f"{name}={value}"]
        return subprocess.run(
            [*command, self.name, "sh", "-c", script], capture_output=True, text=True, timeout=60, check=False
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

    def start(env: Mapping[str, str] = BASE_ENV, setup: str = "", extra: Sequence[str] = ()) -> Server:
        server = Server(server_image, stub_claude_dir, env, setup, extra)
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.remove()


def write_file(path: str, content: object) -> str:
    """Shell that writes content (JSON) to path the way Claude Code does: a temporary file renamed into place."""
    text = shlex.quote(json.dumps(content))
    return f'mkdir -p "$(dirname {path})" && printf %s {text} >{path}.tmp && mv {path}.tmp {path}'


SIGN_IN = write_file(f"{CONFIG_DIR}/.credentials.json", CREDENTIALS)


def signed_in_home(config: object) -> str:
    """Shell that leaves the config directory signed in with the given .claude.json."""
    return f"{SIGN_IN}\n{write_file(CONFIG, config)}"


def started(server: Server) -> Call:
    call = wait_until(server.remote_control_call, timeout=20)
    assert call is not None, server.logs()
    return call


def waiting(server: Server) -> None:
    assert wait_until(lambda: True if WAITING_FOR_LOGIN in server.logs() else None, timeout=20), server.logs()


def test_signing_in_is_the_only_step(start_server: StartServer) -> None:
    """A fresh home waits, on file events; the sign-in alone starts Remote Control, its two questions answered."""
    server = start_server()
    waiting(server)

    time.sleep(2)
    assert server.remote_control_call() is None
    assert server.running(), server.logs()

    signed_in = server.sh(SIGN_IN)
    assert signed_in.returncode == 0, signed_in.stderr

    call = wait_until(server.remote_control_call, timeout=5)

    assert call == (f"{HOME}/{WORKSPACE}", REMOTE_CONTROL), server.logs()
    assert server.logs().count("waiting for setup") == 1
    assert SETUP_COMPLETE in server.logs()
    assert server.read_json(CONFIG) == ANSWERED


def test_a_home_already_signed_in_starts_without_waiting(start_server: StartServer) -> None:
    server = start_server(setup=SIGN_IN)

    started(server)

    assert server.read_json(CONFIG) == ANSWERED
    assert "waiting for setup" not in server.logs()


def test_what_the_sign_in_writes_to_the_config_is_kept(start_server: StartServer) -> None:
    """`claude auth login` replaces .claude.json during the wait, then stores the login: the answers are declared on
    top of what it wrote."""
    server = start_server(setup=write_file(CONFIG, {"before": 1}))
    waiting(server)
    written = {"before": 1, "oauthAccount": {"organizationUuid": "o"}, "projects": {"/elsewhere": {"x": 1}}}

    signed_in = server.sh(f"{write_file(CONFIG, written)} && {SIGN_IN}")
    assert signed_in.returncode == 0, signed_in.stderr

    started(server)
    assert server.read_json(CONFIG) == {
        **written,
        "remoteDialogSeen": True,
        "projects": {"/elsewhere": {"x": 1}, **TRUSTED},
    }


ONE_ANSWER_MISSING: dict[str, dict[str, object]] = {
    "only remote control answered": {"remoteDialogSeen": True},
    "only trust answered": {"projects": TRUSTED},
    "both declined": {
        "remoteDialogSeen": False,
        "projects": {f"{HOME}/{WORKSPACE}": {"hasTrustDialogAccepted": False}},
    },
}


@pytest.mark.parametrize("config", ONE_ANSWER_MISSING.values(), ids=ONE_ANSWER_MISSING.keys())
def test_entrypoint_declares_both_answers_and_keeps_other_settings(
    start_server: StartServer, config: dict[str, object]
) -> None:
    server = start_server(setup=signed_in_home({**config, "keep": {"me": [1, 2]}}))

    started(server)

    assert server.read_json(CONFIG) == {**ANSWERED, "keep": {"me": [1, 2]}}


def test_entrypoint_leaves_an_already_answered_config_untouched(start_server: StartServer) -> None:
    identity = f"stat -c '%i %Y' {CONFIG}"
    server = start_server(setup=f"{signed_in_home(ANSWERED)}\n{identity} >{HOME}/before")

    started(server)

    assert server.sh(f"cat {CONFIG}").stdout == json.dumps(ANSWERED)
    assert server.sh(identity).stdout == server.sh(f"cat {HOME}/before").stdout


# `claude auth login` saving the account details after the login: Claude Code's read, merge and rename under its lock
# on the file (tests/server/test_install.py checks that the real CLI takes that lock).
SAVE_ACCOUNT = f"""until mkdir {CONFIG}.lock 2>/dev/null; do sleep 0.02; done
jq '.oauthAccount = {{organizationUuid: "o"}}' {CONFIG} >{CONFIG}.login && /bin/mv {CONFIG}.login {CONFIG}
rmdir {CONFIG}.lock
"""
ACCOUNT = {"oauthAccount": {"organizationUuid": "o"}}


def test_account_details_saved_during_the_entrypoints_write_are_kept(
    start_server: StartServer, stub_claude_dir: Path
) -> None:
    """The login's save falls between the entrypoint's read of .claude.json and its rename: a stand-in `mv` starts the
    save and gives it a second, in which an entrypoint without the lock would let it through and then undo it."""
    save = f"({SAVE_ACCOUNT}) &\nsleep 1\n"
    write_executable(stub_claude_dir / "bin" / "mv", f'#!/bin/sh\n{save}exec /bin/mv "$@"\n')
    server = start_server(setup=f"{SIGN_IN.replace(' mv ', ' /bin/mv ')}\necho '{{\"before\": 1}}' >{CONFIG}")

    started(server)

    expected = {"before": 1, **ANSWERED, **ACCOUNT}
    assert wait_until(lambda: True if server.read_json(CONFIG) == expected else None, timeout=5), server.logs()
    assert server.sh(f"test -e {CONFIG}.lock").returncode != 0


def test_the_entrypoint_waits_for_a_save_in_progress(start_server: StartServer) -> None:
    """The login holds the lock, with .claude.json already read, when the stored login ends the wait."""
    server = start_server(setup=f"{write_file(CONFIG, {'before': 1})}\nmkdir {CONFIG}.lock")
    waiting(server)
    assert server.sh(SIGN_IN).returncode == 0
    assert wait_until(lambda: True if "waiting for Claude Code's lock" in server.logs() else None, timeout=10)
    assert server.remote_control_call() is None

    saved = server.sh(f"{write_file(CONFIG, {'before': 1, **ACCOUNT})} && rmdir {CONFIG}.lock")
    assert saved.returncode == 0, saved.stderr

    started(server)
    assert server.read_json(CONFIG) == {"before": 1, **ANSWERED, **ACCOUNT}


def test_a_stale_lock_does_not_block_the_start(start_server: StartServer) -> None:
    """A killed process leaves its lock behind, never renewed."""
    server = start_server(setup=f"{SIGN_IN}\nmkdir {CONFIG}.lock\ntouch -d '1 minute ago' {CONFIG}.lock")

    started(server)

    assert server.read_json(CONFIG) == ANSWERED
    assert server.sh(f"test -e {CONFIG}.lock").returncode != 0


@pytest.mark.parametrize("content", ["", " \n\n"], ids=["empty", "whitespace"])
def test_entrypoint_treats_a_blank_config_as_empty(start_server: StartServer, content: str) -> None:
    server = start_server(setup=f"{SIGN_IN}\nprintf %s {shlex.quote(content)} >{CONFIG}")

    started(server)

    assert server.read_json(CONFIG) == ANSWERED


UNREADABLE_CONFIGS = {
    "malformed": "{not json",
    "not an object": "[]",
    "null": "null",
    "two values": '{"a": 1}\n{"b": 2}',
    "a second value with both answers": f"{{}} {json.dumps(ANSWERED)}",
}


@pytest.mark.parametrize("content", UNREADABLE_CONFIGS.values(), ids=UNREADABLE_CONFIGS.keys())
def test_entrypoint_stops_on_a_config_it_cannot_read(start_server: StartServer, content: str) -> None:
    server = start_server(setup=f"{SIGN_IN}\nprintf %s {shlex.quote(content)} >{CONFIG}")

    waited = subprocess.run(["docker", "wait", server.name], capture_output=True, text=True, timeout=20, check=True)

    assert waited.stdout.strip() == "1", server.logs()
    assert f"{CONFIG} is not a valid JSON object" in server.logs()
    left = subprocess.run(["docker", "diff", server.name], capture_output=True, text=True, timeout=20, check=True)
    assert f"{CONFIG}." not in left.stdout, "a temporary file or the lock was left behind"
    kept = subprocess.run(["docker", "cp", f"{server.name}:{CONFIG}", "-"], capture_output=True, timeout=20, check=True)
    with tarfile.open(fileobj=io.BytesIO(kept.stdout)) as archive:
        member = archive.extractfile(".claude.json")
        assert member is not None
        assert member.read().decode() == content


def test_entrypoint_runs_on_the_charts_two_volumes(start_server: StartServer) -> None:
    """The home and the workspace inside it as separate mounts, as the chart lays them out (a fresh config volume
    has no config directory yet): the sign-in is read from and the answers written to CLAUDE_CONFIG_DIR on the
    home's volume, and the server runs in the workspace volume."""
    mounts = ("--tmpfs", f"{HOME}:uid=10001,gid=10001", "--tmpfs", f"{HOME}/{WORKSPACE}:uid=10001,gid=10001")
    server = start_server(setup=SIGN_IN, extra=mounts)

    assert started(server) == (f"{HOME}/{WORKSPACE}", REMOTE_CONTROL)

    assert server.read_json(CONFIG) == ANSWERED
    assert server.sh(f"test -e {HOME}/.claude.json").returncode != 0
    mounted = server.sh(f"grep -c -e ' {HOME} ' -e ' {HOME}/{WORKSPACE} ' /proc/mounts")
    assert mounted.stdout.strip() == "2", mounted.stdout


# A klaude-ready stand-in on the stub directory (first on the image's PATH): `login` until $CLAUDE_CONFIG_DIR/fail
# exists (the directory the entrypoint watches), then the status that file holds.
STUB_READY = """#!/bin/sh
if [ -e "$CLAUDE_CONFIG_DIR/fail" ]; then
    exit "$(cat "$CLAUDE_CONFIG_DIR/fail")"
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
    waiting(server)

    assert server.sh(f"echo 4 >{CONFIG_DIR}/fail.tmp && mv {CONFIG_DIR}/fail.tmp {CONFIG_DIR}/fail").returncode == 0

    waited = subprocess.run(["docker", "wait", server.name], capture_output=True, text=True, timeout=20, check=True)
    assert waited.stdout.strip() == "4", server.logs()
    assert server.remote_control_call() is None


def test_entrypoint_registers_each_mcp_server(start_server: StartServer) -> None:
    servers = {
        "tools": {"type": "http", "url": "https://mcp.example.com/mcp", "headers": {"Authorization": "Bearer ${KEY}"}},
        "local": {"type": "stdio", "command": "tool", "args": ["--flag", "${OTHER}"]},
    }
    env = {**BASE_ENV, "KLAUDE_MCP_SERVERS": json.dumps(servers)}
    server = start_server(env=env, setup=SIGN_IN)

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


# git asks the helpers for a github.com credential, then reports it accepted (a storing helper saves it then).
def test_entrypoint_stops_on_an_mcp_server_claude_code_refuses(server_image: str, tmp_path: Path) -> None:
    refusing = tmp_path / "refusing"
    write_executable(
        refusing / "bin" / "claude",
        '#!/bin/sh\nif [ "$1 $2" = "mcp add-json" ]; then echo "Invalid configuration" >&2; exit 1; fi\n',
    )
    for directory in (refusing, refusing / "bin"):
        directory.chmod(0o755)
    servers = {"tools": {"type": "http", "url": "https://mcp.example.com/mcp"}}
    server = Server(
        server_image,
        refusing,
        {**BASE_ENV, "KLAUDE_MCP_SERVERS": json.dumps(servers)},
        SIGN_IN,
    )
    try:
        exited = wait_until(lambda: None if server.running() else True, timeout=20)
        assert exited, server.logs()
        logs = server.logs()
        assert "Invalid configuration" in logs
        assert "could not register MCP server tools" in logs
    finally:
        server.remove()


FILL_AND_APPROVE = (
    "printf 'protocol=https\\nhost=github.com\\n\\n' | git credential fill | tee /tmp/filled | git credential approve"
)


def test_entrypoint_gives_git_the_token_without_storing_it(start_server: StartServer) -> None:
    token = f"test-token-{uuid.uuid4().hex}"
    # A storing helper already in the home's git config (a session, a user or another tool put it there).
    setup = f"{SIGN_IN}\ngit config --global credential.helper store"
    server = start_server(env={**BASE_ENV, "GH_TOKEN": token}, setup=setup)
    started(server)

    used = server.sh_as_server(f"{FILL_AND_APPROVE} && cat /tmp/filled")

    assert used.returncode == 0, used.stderr
    assert f"password={token}" in used.stdout.splitlines()
    for path in (f"{HOME}/.gitconfig", f"{HOME}/.git-credentials"):
        assert token not in server.sh(f"cat {path} 2>/dev/null || true").stdout, path
    assert server.sh(f"test -e {HOME}/.git-credentials").returncode != 0


def test_entrypoint_sets_no_git_helper_without_a_token(start_server: StartServer) -> None:
    server = start_server(setup=SIGN_IN)
    started(server)

    helpers = server.sh_as_server("git config --get-regexp credential || true")

    assert helpers.stdout == ""


INVALID_ENV = {
    "prefix unset": ({"KLAUDE_WORKSPACE_DIR": WORKSPACE}, "CLAUDE_REMOTE_CONTROL_SESSION_NAME_PREFIX"),
    "prefix empty": ({**BASE_ENV, "CLAUDE_REMOTE_CONTROL_SESSION_NAME_PREFIX": ""}, "CLAUDE_REMOTE_CONTROL_SESSION"),
    "workspace unset": ({"CLAUDE_REMOTE_CONTROL_SESSION_NAME_PREFIX": PREFIX}, "KLAUDE_WORKSPACE_DIR"),
    "workspace empty": ({**BASE_ENV, "KLAUDE_WORKSPACE_DIR": ""}, "KLAUDE_WORKSPACE_DIR"),
    "workspace escapes home": ({**BASE_ENV, "KLAUDE_WORKSPACE_DIR": "../x"}, "KLAUDE_WORKSPACE_DIR"),
    "workspace with a dot segment": ({**BASE_ENV, "KLAUDE_WORKSPACE_DIR": "a/../b"}, "KLAUDE_WORKSPACE_DIR"),
    "workspace absolute": ({**BASE_ENV, "KLAUDE_WORKSPACE_DIR": "/workspace"}, "KLAUDE_WORKSPACE_DIR"),
    "workspace trailing slash": ({**BASE_ENV, "KLAUDE_WORKSPACE_DIR": "workspace/"}, "KLAUDE_WORKSPACE_DIR"),
    "workspace empty segment": ({**BASE_ENV, "KLAUDE_WORKSPACE_DIR": "a//b"}, "KLAUDE_WORKSPACE_DIR"),
    "workspace newline": ({**BASE_ENV, "KLAUDE_WORKSPACE_DIR": "a\nb"}, "KLAUDE_WORKSPACE_DIR"),
    "home relative": ({**BASE_ENV, "HOME": "home"}, "HOME"),
    "config dir relative": ({**BASE_ENV, "CLAUDE_CONFIG_DIR": ".claude"}, "CLAUDE_CONFIG_DIR"),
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
