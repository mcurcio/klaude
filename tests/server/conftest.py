"""Shared fixtures for the server image's tests: every script runs inside the built image, never on the host."""

import os
import re
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
VALUES = REPO_ROOT / "charts" / "klaude" / "values.yaml"
HOME = "/home/claude"
# The image's CLAUDE_CONFIG_DIR, on the chart's config volume (the home): Claude Code's state, .claude.json included.
CONFIG_DIR = f"{HOME}/.claude"
CLAUDE_DIR = "/opt/klaude/claude"
CLAUDE_BIN = f"{CLAUDE_DIR}/bin/claude"
# The image's PATH after its first entry (the installed Claude Code), for tests that put a stub directory first.
SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# Where the API signals the end of a sign-in, a memory volume the server only watches.
SETUP_SIGNAL_DIR = "/run/klaude-setup"
# What the server container mounts of the chart's volumes: volume, sub-path, path (tests/chart/test_render.py holds the
# chart to it, and that setup-signal is read-only). `run` and `setup-signal` are memory volumes there.
SERVER_MOUNTS = (
    ("workspace", "", HOME),
    ("config", ".claude", CONFIG_DIR),
    *(
        ("workspace", f".klaude/claude/{folder}", f"{CONFIG_DIR}/{folder}")
        for folder in ("projects", "file-history", "uploads", "child-logs", "telemetry")
    ),
    ("workspace", ".klaude/tmp", "/tmp"),  # noqa: S108 - the container's own
    ("run", "", "/run/klaude"),
    ("setup-signal", "", SETUP_SIGNAL_DIR),
)
# The same for the Docker sidecar, its data on a volume with a file system (docker.storage.volumeMode Filesystem).
DOCKER_DATA_MOUNT = ("docker-data", "", "/var/lib/docker")
DOCKER_MOUNTS = (
    ("workspace", "", HOME),
    ("workspace", ".klaude/tmp", "/tmp"),  # noqa: S108 - the container's own
    ("docker-run", "", "/run/klaude-docker"),
    DOCKER_DATA_MOUNT,
)
DOCKER_HOST = "unix:///run/klaude-docker/docker.sock"
# The docker-disk container's command, and where it and the sidecar have the raw volume.
DOCKER_DEVICE = "/dev/klaude-docker"
DOCKER_DISK_COMMAND = ("mke2fs", "-q", "-F", "-t", "ext4", "-m", "0", "-E", "nodiscard", DOCKER_DEVICE)
# Where a test needs no other volume: the memory volumes alone (read-only, as the server has the signal's).
RUN_VOLUME = ("--tmpfs", "/run/klaude:uid=10001,gid=10001")
SETUP_VOLUME = ("--tmpfs", f"{SETUP_SIGNAL_DIR}:ro")
# Lets a container reach a server on the test host (Docker Desktop and Linux alike).
HOST_GATEWAY = ("--add-host", "host.docker.internal:host-gateway")

# A stand-in for Claude Code: records each call as a JSON line {"cwd", "argv"} in $HOME/calls.log, and for
# `remote-control` stays running like the real server.
STUB_CLAUDE = """#!/bin/sh
jq -nc --arg cwd "$PWD" '{cwd: $cwd, argv: $ARGS.positional}' --args -- "$@" >>"$HOME/calls.log"
if [ "${1:-}" = remote-control ]; then
    exec sleep 3600
fi
"""

# `python3 -c WRITES <command>...` runs the command with its stdout and stderr on one pipe and prints what each write to
# it held, as JSON. In a pipe with O_DIRECT each write is a packet, and a read returns one; a write over 4096 bytes is
# several, as it is open to other writers in between.
WRITES = """
import json, os, subprocess, sys
reader, writer = os.pipe2(os.O_DIRECT)
process = subprocess.Popen(sys.argv[1:], stdout=writer, stderr=writer)
os.close(writer)
print(json.dumps([write.decode() for write in iter(lambda: os.read(reader, 65536), b"")]))
sys.exit(process.wait())
"""


@pytest.fixture(scope="session")
def server_image() -> str:
    """The server image under test: KLAUDE_SERVER_IMAGE, else built from this checkout once per session."""
    image = os.environ.get("KLAUDE_SERVER_IMAGE")
    if image:
        return image
    image = "klaude-server:test"
    subprocess.run(["docker", "build", "--target", "server", "-t", image, "."], cwd=REPO_ROOT, check=True)
    return image


def run(
    image: str,
    *argv: str,
    env: Mapping[str, str],
    volumes: Mapping[Path, str],
    extra: Sequence[str] = (),
) -> subprocess.CompletedProcess[str]:
    """`docker run --rm` the image (through its tini entrypoint) with argv as the command; never raises on exit."""
    command = ["docker", "run", "--rm"]
    for name, value in env.items():
        command += ["-e", f"{name}={value}"]
    for host_path, container_path in volumes.items():
        command += ["-v", f"{host_path}:{container_path}"]
    command += [*extra, image, *argv]
    return subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)


def wait_until[T](probe: Callable[[], T | None], timeout: float) -> T | None:
    """Poll probe until it returns a value other than None, or the timeout passes."""
    deadline = time.monotonic() + timeout
    while True:
        value = probe()
        if value is not None or time.monotonic() >= deadline:
            return value
        time.sleep(0.1)


class PodVolumes:
    """The pod's volumes as Docker volumes, prepared by the image's own init step and mounted as the chart mounts them.

    They outlive a container, as the pod's outlive a restart of one. With workspace_size (mount(8)'s size, such as
    "200m") the workspace volume is that small, and in memory."""

    def __init__(self, image: str, more: Sequence[str] = (), workspace_size: str = "") -> None:
        self.image = image
        unique = uuid.uuid4().hex[:12]
        self.names = {
            volume: f"klaude-test-{volume}-{unique}" for volume in ("config", "workspace", "run", "setup-signal", *more)
        }
        if workspace_size:
            small = ("--opt", "type=tmpfs", "--opt", "device=tmpfs", "--opt", f"o=size={workspace_size}")
            create = ["docker", "volume", "create", *small, self.names["workspace"]]
            subprocess.run(create, capture_output=True, check=True, timeout=60)
            # Docker unmounts it, and loses what it holds, once no container has it: remove() ends this one.
            hold = ["docker", "run", "-d", *self._mount("workspace", "", "/held"), image, "sleep", "infinity"]
            subprocess.run(hold, capture_output=True, check=True, timeout=60)
        # Writable by the pod's user, as fsGroup makes them.
        whole = [option for volume in self.names for option in self._mount(volume, "", f"/volumes/{volume}")]
        owned = run(image, "chown", "10001:10001", *self._roots(), env={}, volumes={}, extra=(*whole, "--user", "0"))
        assert owned.returncode == 0, owned.stderr
        prepared = run(image, "klaude-prepare-volumes", env={}, volumes={}, extra=("--read-only", *whole))
        assert prepared.returncode == 0, prepared.stderr

    def _roots(self) -> list[str]:
        return [f"/volumes/{volume}" for volume in self.names]

    def _mount(self, volume: str, sub_path: str, path: str) -> tuple[str, str]:
        below = f",volume-subpath={sub_path}" if sub_path else ""
        return ("--mount", f"type=volume,src={self.names[volume]},dst={path},volume-nocopy{below}")

    def server_options(self) -> list[str]:
        """`docker run` options for the server container: the chart's mounts, and its read-only root."""
        return ["--read-only", *self.mount_options(SERVER_MOUNTS)]

    def mount_options(self, mounts: Sequence[tuple[str, str, str]]) -> list[str]:
        return [option for mount in mounts for option in self._mount(*mount)]

    def remove(self) -> None:
        """Removes them, and first any container that still has one: Docker keeps a volume in use."""
        for name in self.names.values():
            users = ["docker", "ps", "-aq", "--filter", f"volume={name}"]
            containers = subprocess.run(users, capture_output=True, text=True, check=False).stdout.split()
            if containers:
                subprocess.run(["docker", "rm", "-f", *containers], capture_output=True, check=False)
        subprocess.run(["docker", "volume", "rm", "-f", *self.names.values()], capture_output=True, check=False)


@pytest.fixture
def pod_volumes(server_image: str) -> Iterator[PodVolumes]:
    volumes = PodVolumes(server_image)
    yield volumes
    volumes.remove()


def write_executable(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(0o755)
    return path


@pytest.fixture
def stub_claude_dir(tmp_path: Path) -> Path:
    """A directory to mount at CLAUDE_DIR, holding the stub `claude` at bin/claude."""
    directory = tmp_path / "claude-dir"
    write_executable(directory / "bin" / "claude", STUB_CLAUDE)
    directory.chmod(0o755)
    (directory / "bin").chmod(0o755)
    return directory


def chart_claude_code() -> dict[str, str]:
    """The chart's default claudeCode values: the one home of the tested Claude Code version."""
    values = yaml.safe_load(VALUES.read_text())["claudeCode"]
    return {
        "version": str(values["version"]),
        "amd64": str(values["sha256"]["amd64"]),
        "arm64": str(values["sha256"]["arm64"]),
        "downloadBaseUrl": str(values["downloadBaseUrl"]),
    }


ENTRYPOINT = REPO_ROOT / "images" / "server" / "entrypoint.sh"


def entrypoint_stop_limit() -> int:
    """The entrypoint's stop_limit: the seconds a server has to stop before it is killed."""
    found = re.search(r"^stop_limit=(\d+)$", ENTRYPOINT.read_text(), re.MULTILINE)
    assert found is not None, "no stop_limit=<seconds> line in the entrypoint"
    return int(found[1])


def entrypoint_stop_waits() -> list[int]:
    """The seconds of each `wait_at_most` the entrypoint calls, in order. Fails on one whose limit it cannot read."""
    waits = []
    for limit in re.findall(r"^\s*wait_at_most (\S+)", ENTRYPOINT.read_text(), re.MULTILINE):
        if limit in ('"$stop_limit"', "$stop_limit"):
            waits.append(entrypoint_stop_limit())
        else:
            assert limit.isdigit(), f"wait_at_most {limit}: neither a number of seconds nor $stop_limit"
            waits.append(int(limit))
    return waits


class ReleaseSite:
    """A stand-in for Claude Code's release site on the test host: serves `files` by URL path, records requests.

    `unavailable` counts, per path, the requests still to answer 503 before the file is served.
    """

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.unavailable: dict[str, int] = {}
        self.requests: list[str] = []
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                site.requests.append(self.path)
                if site.unavailable.get(self.path, 0) > 0:
                    site.unavailable[self.path] -= 1
                    self.send_error(503)
                    return
                body = site.files.get(self.path)
                if body is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                pass

        # Every interface: a container reaches the host through the Docker bridge, not loopback.
        self._server = ThreadingHTTPServer(("0.0.0.0", 0), Handler)  # noqa: S104
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.base_url = f"http://host.docker.internal:{self._server.server_port}/releases"
        self._stopped = False

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


@pytest.fixture
def release_site() -> Iterator[ReleaseSite]:
    site = ReleaseSite()
    yield site
    site.stop()


@pytest.fixture(scope="session")
def chart_default_claude(server_image: str, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The chart's default Claude Code, installed by the image's own install step once for the whole run: the directory
    to mount at CLAUDE_DIR."""
    dest = tmp_path_factory.mktemp("real-claude")
    fetched = subprocess.run(
        ["sh", str(REPO_ROOT / "tests" / "server" / "fetch_claude.sh"), server_image, str(dest)],
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    assert fetched.returncode == 0, fetched.stderr
    assert fetched.stdout.splitlines()[-1] == str(dest / "claude" / "bin" / "claude")
    return dest / "claude"
