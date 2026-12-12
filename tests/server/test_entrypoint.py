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

from tests.server.conftest import (
    CLAUDE_DIR,
    CONFIG_DIR,
    HOME,
    RUN_VOLUME,
    SETUP_SIGNAL_DIR,
    SETUP_VOLUME,
    WRITES,
    PodVolumes,
    run,
    wait_until,
    write_executable,
)

pytestmark = pytest.mark.docker

WORKSPACE = "workspace"
NAME = "test-server"
BASE_ENV = {"KLAUDE_NAME": NAME}
CREDENTIALS = {"claudeAiOauth": {"accessToken": "a", "refreshToken": "r"}}
WAITING_FOR_LOGIN = "klaude-entrypoint: waiting for setup (next step: login)"
SETUP_COMPLETE = "klaude-entrypoint: setup complete"
# No server opens a session by itself: every session is one that someone started.
REMOTE_CONTROL = ["remote-control", "--name", NAME, "--no-create-session-in-dir"]
CONFIG = f"{CONFIG_DIR}/.claude.json"
# What Claude Code saves when someone accepts its two prompts: workspace trust and "Enable Remote Control?".
TRUSTED = {f"{HOME}/{WORKSPACE}": {"hasTrustDialogAccepted": True}}
ANSWERED = {"remoteDialogSeen": True, "projects": TRUSTED}

# One recorded call of the stub: its working directory and its arguments.
type Call = tuple[str, list[str]]


def mounts_at(option: str, directory: str) -> bool:
    """Whether a `docker run` option (--tmpfs's or --mount's value) mounts something at directory."""
    return option == directory or option.startswith(f"{directory}:") or f"dst={directory}," in f"{option},"


class Server:
    """A detached server container running the entrypoint, after an optional shell setup of its home."""

    def __init__(  # noqa: PLR0913 - the container's parts, each a test's to vary
        self,
        image: str,
        claude_dir: Path,
        env: Mapping[str, str],
        setup: str,
        extra: Sequence[str] = (),
        *,
        setup_volume: bool = True,
    ) -> None:
        self.name = f"klaude-server-test-{uuid.uuid4().hex[:12]}"
        command = ["docker", "run", "-d", "--name", self.name, "-v", f"{claude_dir}:{CLAUDE_DIR}:ro", *extra]
        # The memory volumes, unless extra mounts one there (or, for the signal's, the test runs without it).
        volumes = (("/run/klaude", RUN_VOLUME), *(((SETUP_SIGNAL_DIR, SETUP_VOLUME),) if setup_volume else ()))
        for directory, volume in volumes:
            if not any(mounts_at(option, directory) for option in extra):
                command += volume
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

    def exit_status(self) -> int:
        """Waits until the container has ended."""
        waited = subprocess.run(["docker", "wait", self.name], capture_output=True, text=True, timeout=20, check=True)
        return int(waited.stdout)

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

    def start(
        env: Mapping[str, str] = BASE_ENV, setup: str = "", extra: Sequence[str] = (), *, setup_volume: bool = True
    ) -> Server:
        server = Server(server_image, stub_claude_dir, env, setup, extra, setup_volume=setup_volume)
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
    """A fresh home waits, on file events; the sign-in alone starts Remote Control, its two questions answered. The
    sign-in is written from inside the server container, as `claude auth login` run there writes it: the event in
    CLAUDE_CONFIG_DIR ends the wait."""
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


def test_without_the_signal_volume_a_sign_in_still_ends_the_wait(start_server: StartServer) -> None:
    """The image run without the chart's setup-signal volume (a plain `docker run`, or manifests of one's own) waits for
    the sign-in, and a sign-in in its own container ends the wait: the directory it watches is the image's."""
    server = start_server(setup_volume=False)
    waiting(server)

    signed_in = server.sh(SIGN_IN)
    assert signed_in.returncode == 0, signed_in.stderr

    assert started(server) == (f"{HOME}/{WORKSPACE}", REMOTE_CONTROL), server.logs()


class SignalVolume:
    """The setup-signal memory volume, shared by two containers as in the pod: the server's mount read-only, and the
    API's writable one in a container of its own. A file event crosses between them only because the volume is in
    memory, which is what the chart relies on."""

    def __init__(self, image: str) -> None:
        self.image = image
        self.name = f"klaude-test-setup-signal-{uuid.uuid4().hex[:12]}"
        options = ("--opt", "type=tmpfs", "--opt", "device=tmpfs", "--opt", "o=uid=10001,gid=10001,size=1m")
        subprocess.run(["docker", "volume", "create", *options, self.name], capture_output=True, check=True, timeout=60)

    def server_options(self) -> tuple[str, ...]:
        return ("--mount", f"type=volume,src={self.name},dst={SETUP_SIGNAL_DIR},volume-nocopy,readonly")

    def signal(self) -> None:
        """What the API does when a sign-in ends: a new file renamed into place, from its own container."""
        script = f'tmp=$(mktemp {SETUP_SIGNAL_DIR}/.changed.XXXXXX) && mv "$tmp" {SETUP_SIGNAL_DIR}/changed'
        mount = ("--mount", f"type=volume,src={self.name},dst={SETUP_SIGNAL_DIR},volume-nocopy")
        result = run(self.image, "sh", "-c", script, env={}, volumes={}, extra=mount)
        assert result.returncode == 0, result.stderr

    def remove(self) -> None:
        users = ["docker", "ps", "-aq", "--filter", f"volume={self.name}"]
        containers = subprocess.run(users, capture_output=True, text=True, check=False).stdout.split()
        if containers:
            subprocess.run(["docker", "rm", "-f", *containers], capture_output=True, check=False)
        subprocess.run(["docker", "volume", "rm", "-f", self.name], capture_output=True, check=False)


@pytest.fixture
def signal_volume(server_image: str) -> Iterator[SignalVolume]:
    volume = SignalVolume(server_image)
    yield volume
    volume.remove()


# The login is written where the server's watch cannot see it: in a directory it does not watch, read through a link in
# CLAUDE_CONFIG_DIR. As under a VM runtime, where the API's write to the shared config volume raises no event in the
# server's container, the login is there and no watched directory has an event.
UNSEEN = f"{HOME}/unseen"
UNSEEN_LINK = f"mkdir -p {UNSEEN} && ln -s {UNSEEN}/credentials.json {CONFIG_DIR}/.credentials.json"
UNSEEN_SIGN_IN = write_file(f"{UNSEEN}/credentials.json", CREDENTIALS)


def test_a_sign_in_by_the_api_ends_the_wait_through_its_signal(
    start_server: StartServer, signal_volume: SignalVolume
) -> None:
    """Only the signal ends the wait for a login that raised no event, and only once klaude-ready passes."""
    server = start_server(setup=f"mkdir -p {CONFIG_DIR} && {UNSEEN_LINK}", extra=signal_volume.server_options())
    waiting(server)

    # A signal while still signed out: one more check, and the wait goes on.
    signal_volume.signal()
    time.sleep(2)
    assert server.remote_control_call() is None
    assert server.running(), server.logs()
    assert server.logs().count("waiting for setup") == 1

    # The login arrives with no event in any watched directory: nothing wakes the server.
    signed_in = server.sh(UNSEEN_SIGN_IN)
    assert signed_in.returncode == 0, signed_in.stderr
    time.sleep(2)
    assert server.remote_control_call() is None, "the login was seen without an event: the test proves nothing"

    signal_volume.signal()

    call = wait_until(server.remote_control_call, timeout=5)
    assert call == (f"{HOME}/{WORKSPACE}", REMOTE_CONTROL), server.logs()
    assert SETUP_COMPLETE in server.logs()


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


def test_entrypoint_runs_on_the_charts_volumes(start_server: StartServer, pod_volumes: PodVolumes) -> None:
    """The volumes as the chart lays them out, below a read-only root: the sign-in is read from and the answers written
    to the config volume, and the server runs in the workspace volume."""
    server = start_server(setup=SIGN_IN, extra=pod_volumes.server_options())

    assert started(server) == (f"{HOME}/{WORKSPACE}", REMOTE_CONTROL)

    assert server.read_json(CONFIG) == ANSWERED
    assert server.sh(f"test -e {HOME}/.claude.json").returncode != 0


def test_what_a_session_installed_is_for_the_sessions_alone(start_server: StartServer) -> None:
    tools = f"{HOME}/.local/bin"
    broken = f"mkdir -p {tools} && printf '#!/bin/sh\\nexit 1\\n' >{tools}/jq && chmod +x {tools}/jq"
    # The stand-in for Claude Code needs the image's jq itself.
    server = start_server(setup=f"{SIGN_IN}\n{broken}")

    assert wait_until(lambda: server.sh("pgrep -f 'sleep 3600'").stdout or None, 20), server.logs()

    assert f":{tools}:" in server.server_env()["PATH"]


def test_tmp_is_emptied_at_the_start(start_server: StartServer) -> None:
    """It is on a volume, so it outlives the container. A read-only directory in it is no obstacle."""
    server = start_server(
        setup=f"{SIGN_IN}\nmkdir -p /tmp/a/b && touch /tmp/a/b/c /tmp/.d && chmod a-w /tmp/a/b /tmp/a"
    )

    started(server)

    assert server.sh("ls -A /tmp").stdout == ""


def test_a_tmp_that_is_gone_is_named(server_image: str, stub_claude_dir: Path) -> None:
    """The kubelet makes a mount's missing folder again, as root's."""
    extra = ("--mount", "type=tmpfs,dst=/tmp,tmpfs-mode=0755", *RUN_VOLUME)

    result = run(
        server_image, "klaude-entrypoint", env=BASE_ENV, volumes={stub_claude_dir: f"{CLAUDE_DIR}:ro"}, extra=extra
    )

    assert result.returncode == 1
    assert "Its folder on the workspace volume, ~/.klaude, may have been deleted" in result.stderr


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


# -- one server per repository -----------------------------------------------------------------------------------------


LIMITS = {"KLAUDE_SESSIONS_PER_REPOSITORY": "4", "KLAUDE_MIN_FREE_SPACE": "2Gi"}


def repositories(*names: str) -> dict[str, str]:
    """The environment for these repositories, whose origins are at $HOME/origins."""
    entries = [{"name": name, "url": f"file://{HOME}/origins/{name}.git", "setup": ""} for name in names]
    return {**BASE_ENV, "KLAUDE_REPOSITORIES": json.dumps(entries), **LIMITS}


ORIGINS = f"""{SIGN_IN}
export GIT_AUTHOR_NAME=a GIT_AUTHOR_EMAIL=a@example.com GIT_COMMITTER_NAME=a GIT_COMMITTER_EMAIL=a@example.com
for name in app docs; do
    git init -q -b main {HOME}/origins/$name.git
    git -C {HOME}/origins/$name.git commit -q --allow-empty -m one
done"""


def served(server: Server, *names: str) -> None:
    """Waits until each repository's server runs, with its own arguments and folder."""
    expected = [
        (
            f"{HOME}/{WORKSPACE}/{name}",
            [
                *("remote-control", "--name", f"{NAME} {name}", "--no-create-session-in-dir"),
                *("--spawn", "worktree", "--capacity", "4"),
                *("--settings", "/usr/local/share/klaude/claude-settings.json"),
            ],
        )
        for name in sorted(names)
    ]
    assert wait_until(lambda: True if sorted(server.calls()) == expected else None, timeout=20), server.logs()


def test_each_repository_gets_a_server_and_a_clone(start_server: StartServer) -> None:
    server = start_server(env=repositories("app", "docs"), setup=ORIGINS)

    served(server, "app", "docs")

    for name in ("app", "docs"):
        clone = f"{HOME}/{WORKSPACE}/.repositories/{name}.git"
        assert server.sh(f"git -C {clone} rev-parse refs/remotes/origin/HEAD").returncode == 0


def test_a_failed_clone_is_logged_and_stops_no_server(start_server: StartServer) -> None:
    server = start_server(env=repositories("gone", "docs"), setup=ORIGINS)

    served(server, "gone", "docs")

    assert "gone: klaude: could not clone the repository: " in server.logs()


TELEMETRY_ATTRIBUTES = "service.name=klaude,k8s.pod.name=p"


def resource_attributes(server: Server) -> dict[str, str | None]:
    """Each running server's folder, and its OTEL_RESOURCE_ATTRIBUTES (None when unset)."""
    script = (
        'for p in /proc/[0-9]*; do [ "$(tr "\\0" " " < "$p/cmdline" 2>/dev/null)" = "sleep 3600 " ] || continue; '
        'printf "%s\\t%s\\n" "$(readlink "$p/cwd")" '
        '"$(tr "\\0" "\\n" < "$p/environ" | sed -n "s/^OTEL_RESOURCE_ATTRIBUTES=/=/p")"; done'
    )
    found: dict[str, str | None] = {}
    for line in server.sh(script).stdout.splitlines():
        directory, _, value = line.partition("\t")
        found[directory] = value[1:] if value else None
    return found


def test_each_repository_server_names_its_repository_in_the_telemetry(start_server: StartServer) -> None:
    server = start_server(
        env={**repositories("app", "docs"), "OTEL_RESOURCE_ATTRIBUTES": TELEMETRY_ATTRIBUTES}, setup=ORIGINS
    )
    served(server, "app", "docs")

    assert resource_attributes(server) == {
        f"{HOME}/{WORKSPACE}/{name}": f"{TELEMETRY_ATTRIBUTES},klaude.repository={name}" for name in ("app", "docs")
    }


def test_no_telemetry_attributes_are_made_up(start_server: StartServer) -> None:
    server = start_server(env=repositories("app"), setup=ORIGINS)
    served(server, "app")

    assert resource_attributes(server) == {f"{HOME}/{WORKSPACE}/app": None}


def test_the_server_without_repositories_keeps_the_attributes_as_they_are(start_server: StartServer) -> None:
    server = start_server(env={**BASE_ENV, "OTEL_RESOURCE_ATTRIBUTES": TELEMETRY_ATTRIBUTES}, setup=SIGN_IN)
    started(server)

    assert server.server_env()["OTEL_RESOURCE_ATTRIBUTES"] == TELEMETRY_ATTRIBUTES


def test_the_locks_a_killed_git_left_are_gone_after_a_restart(start_server: StartServer) -> None:
    server = start_server(env=repositories("app"), setup=ORIGINS)
    served(server, "app")
    clone = f"{HOME}/{WORKSPACE}/.repositories/app.git"
    left = " ".join(f"{clone}/{file}.lock" for file in ("config", "HEAD", "packed-refs", "refs/remotes/origin/main"))
    assert server.sh(f"touch {left} && rm {HOME}/calls.log").returncode == 0

    subprocess.run(["docker", "restart", "-t", "15", server.name], capture_output=True, timeout=60, check=True)

    served(server, "app")
    assert "could not" not in server.logs()
    assert server.sh(f"find {clone} -name '*.lock'").stdout == ""
    assert server.sh(f"git -C {clone} config remote.origin.url").stdout == f"file://{HOME}/origins/app.git\n"


# A stand-in for git, first on the scripts' PATH: how many fetch at once goes to ~/at-once, and "slow" never ends.
COUNTING_GIT = f"""#!/bin/bash
[[ " $* " == *" fetch "* ]] || exec /usr/bin/git "$@"
mkdir -p {HOME}/running && touch {HOME}/running/$$
ls {HOME}/running | wc -l >>{HOME}/at-once
[[ $* != */slow.git* ]] || exec sleep 600
sleep 1
/usr/bin/git "$@"
status=$?
rm {HOME}/running/$$
exit "$status"
"""


@pytest.fixture
def counting_git(tmp_path: Path) -> tuple[str, ...]:
    """`docker run` options that put COUNTING_GIT into the container."""
    git = write_executable(tmp_path / "counting" / "git", COUNTING_GIT)
    return ("-v", f"{git}:/usr/local/bin/git:ro")


def test_at_most_three_first_clones_run_at_once(start_server: StartServer, counting_git: tuple[str, ...]) -> None:
    names = ("app", "docs", "c", "d", "e", "f")
    setup = ORIGINS.replace("app docs", " ".join(names))
    server = start_server(env=repositories(*names), setup=setup, extra=counting_git)

    served(server, *names)

    at_once = [int(line) for line in server.sh(f"cat {HOME}/at-once").stdout.split()]
    assert len(at_once) == 6
    assert max(at_once) == 3


def test_a_clone_that_hangs_delays_no_other_server(start_server: StartServer, counting_git: tuple[str, ...]) -> None:
    others = ("app", "docs", "c", "d", "e")
    setup = ORIGINS.replace("app docs", " ".join(("slow", *others)))
    server = start_server(env=repositories("slow", *others), setup=setup, extra=counting_git)

    served(server, *others)

    assert server.sh(f"test -d {HOME}/{WORKSPACE}/.repositories/slow.git.partial").returncode == 0


def test_a_repository_with_a_clone_waits_for_no_turn(start_server: StartServer, counting_git: tuple[str, ...]) -> None:
    hanging = ("a.slow", "b.slow", "c.slow")
    setup = ORIGINS.replace("app docs", " ".join(("app", *hanging)))
    setup += f"\ngit clone -q --bare {HOME}/origins/app.git {HOME}/{WORKSPACE}/.repositories/app.git"
    server = start_server(env=repositories(*hanging, "app"), setup=setup, extra=counting_git)

    served(server, "app")


def test_sigterm_stops_every_server_at_once(start_server: StartServer, pod_volumes: PodVolumes) -> None:
    server = start_server(env=repositories("app", "docs"), setup=ORIGINS, extra=pod_volumes.server_options())
    served(server, "app", "docs")

    begun = time.monotonic()
    subprocess.run(["docker", "stop", "-t", "15", server.name], capture_output=True, timeout=60, check=True)

    assert time.monotonic() - begun < 5
    assert server.exit_status() == 0
    assert "server ended" not in server.logs()
    left = run(pod_volumes.image, "ls", "/run/klaude", env={}, volumes={}, extra=pod_volumes.server_options())
    assert "stopping" in left.stdout.split()


def test_a_server_that_does_not_stop_is_killed(start_server: StartServer, stub_claude_dir: Path) -> None:
    stubborn = "#!/bin/bash\ntrap '' TERM\necho running >&2\nwhile :; do sleep 1; done\n"
    write_executable(stub_claude_dir / "bin" / "claude", stubborn)
    # With 2 seconds for the entrypoint's stop_limit.
    copy = f"{HOME}/impatient"
    impatient = f"sed 's/^stop_limit=[0-9]*$/stop_limit=2/' /usr/local/bin/klaude-entrypoint >{copy}\n"
    server = start_server(setup=f"{SIGN_IN}\n{impatient}grep -qx stop_limit=2 {copy}\nexec bash {copy}")
    assert wait_until(lambda: True if "klaude: running" in server.logs() else None, timeout=20), server.logs()

    subprocess.run(["docker", "stop", "-t", "15", server.name], capture_output=True, timeout=60, check=True)

    assert server.exit_status() == 0


@pytest.mark.parametrize(("signal", "status"), [("KILL", 137), ("TERM", 143)])
def test_the_first_server_to_end_ends_the_container(start_server: StartServer, signal: str, status: int) -> None:
    server = start_server(env=repositories("app", "docs"), setup=ORIGINS)
    served(server, "app", "docs")

    find = (
        "for p in /proc/[0-9]*; do"
        f' [ "$(readlink $p/cwd)" = {HOME}/{WORKSPACE}/docs ] && grep -q "^sleep" $p/comm && basename $p; done'
    )
    assert server.sh(f"kill -{signal} $({find} || true)").returncode == 0

    assert server.exit_status() == status
    assert f"docs: server ended (exit {status}); restarting the container" in server.logs()


def test_a_sigterm_while_the_container_stops_cuts_no_servers_stop_short(
    start_server: StartServer, stub_claude_dir: Path
) -> None:
    """docs' server ends; app's, asked to stop, takes 5 s to free its folder. The pod's SIGTERM comes in between."""
    script = f"""#!/bin/bash
[ "$1" = remote-control ] || exit 0
[ "$PWD" = {HOME}/{WORKSPACE}/app ] || {{ sleep 3; exit 3; }}
trap 'stopping=1' TERM
while [ -z "${{stopping:-}}" ]; do sleep 0.2; done
sleep 5
echo stopped >&2
"""
    write_executable(stub_claude_dir / "bin" / "claude", script)
    server = start_server(env=repositories("app", "docs"), setup=ORIGINS)
    ended = "docs: server ended (exit 3); restarting the container"
    assert wait_until(lambda: True if ended in server.logs() else None, timeout=20), server.logs()

    subprocess.run(["docker", "stop", "-t", "15", server.name], capture_output=True, timeout=60, check=True)

    assert server.exit_status() == 3
    assert "app: stopped" in server.logs().splitlines()


def test_a_server_that_ends_well_still_restarts_the_container(start_server: StartServer, stub_claude_dir: Path) -> None:
    """Its last words reach the log, each line with the repository's name."""
    script = "#!/bin/sh\necho 'on stdout'\necho 'on stderr' >&2\n"
    write_executable(stub_claude_dir / "bin" / "claude", script)
    server = start_server(setup=SIGN_IN)

    assert server.exit_status() == 1
    logs = server.logs().splitlines()
    for line in ("on stdout", "on stderr", "server ended (exit 0); restarting the container"):
        assert f"klaude: {line}" in logs


def test_every_writer_puts_whole_lines_in_the_log(server_image: str, stub_claude_dir: Path) -> None:
    """They share it: a write that ends inside a line can have another writer's line after it."""
    script = """#!/bin/sh
echo 'on stdout'
seq -f 'app: session %g started' 2000 >/run/klaude/log
printf 'on stderr\\nlast words' >&2
"""
    write_executable(stub_claude_dir / "bin" / "claude", script)
    command = f"{SIGN_IN} && exec python3 -c {shlex.quote(WRITES)} klaude-entrypoint"

    result = run(
        server_image, "sh", "-c", command, env=BASE_ENV, volumes={stub_claude_dir: CLAUDE_DIR}, extra=RUN_VOLUME
    )

    assert result.returncode == 1, result.stderr
    writes = json.loads(result.stdout)
    assert [write for write in writes if not write.endswith("\n")] == []
    lines = "".join(writes).splitlines()
    for line in ("on stdout", "on stderr", "last words", "server ended (exit 0); restarting the container"):
        assert f"klaude: {line}" in lines
    assert lines.count("app: session 2000 started") == 1


def test_the_hooks_lines_reach_the_log(start_server: StartServer) -> None:
    server = start_server(setup=SIGN_IN)
    started(server)

    server.sh("echo 'app: session 1 started' >/run/klaude/log")

    assert wait_until(lambda: True if "app: session 1 started" in server.logs().splitlines() else None, timeout=5)


ONE_REPOSITORY = repositories("app")
INVALID_ENV = {
    "name unset": ({}, "KLAUDE_NAME"),
    "name empty": ({"KLAUDE_NAME": ""}, "KLAUDE_NAME"),
    "repositories not json": ({**BASE_ENV, "KLAUDE_REPOSITORIES": "["}, "KLAUDE_REPOSITORIES"),
    "repositories an object": ({**BASE_ENV, "KLAUDE_REPOSITORIES": "{}"}, "KLAUDE_REPOSITORIES"),
    "a repository that climbs": (repositories("../app"), "KLAUDE_REPOSITORIES"),
    "a repository with a newline": (repositories("app\nb"), "KLAUDE_REPOSITORIES"),
    "two repositories of one name": (repositories("app", "app"), "KLAUDE_REPOSITORIES"),
    "a repository without a url": ({**ONE_REPOSITORY, "KLAUDE_REPOSITORIES": '[{"name": "a"}]'}, "KLAUDE_REPOSITORIES"),
    "sessions unset": ({**ONE_REPOSITORY, "KLAUDE_SESSIONS_PER_REPOSITORY": ""}, "KLAUDE_SESSIONS_PER_REPOSITORY"),
    "sessions no number": (
        {**ONE_REPOSITORY, "KLAUDE_SESSIONS_PER_REPOSITORY": "4x"},
        "KLAUDE_SESSIONS_PER_REPOSITORY",
    ),
    "free space unset": ({**ONE_REPOSITORY, "KLAUDE_MIN_FREE_SPACE": ""}, "KLAUDE_MIN_FREE_SPACE"),
    "free space without a unit": ({**ONE_REPOSITORY, "KLAUDE_MIN_FREE_SPACE": "2"}, "KLAUDE_MIN_FREE_SPACE"),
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
