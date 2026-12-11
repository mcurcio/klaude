"""Docker for the sessions: the chart's dockerd.sh in its pinned docker:dind image, used from the server container.

The containers share volumes, mounts and network as in the pod (tests/chart/test_render.py holds the chart to the tables
used here). The images run in it are made from the sidecar's own files: nothing is downloaded but the pinned image."""

from __future__ import annotations

import subprocess
import uuid
from typing import TYPE_CHECKING

import pytest
import yaml

from tests.server.conftest import (
    CONFIG_DIR,
    DOCKER_DATA_MOUNT,
    DOCKER_DEVICE,
    DOCKER_DISK_COMMAND,
    DOCKER_HOST,
    DOCKER_MOUNTS,
    HOME,
    REPO_ROOT,
    RUN_VOLUME,
    VALUES,
    PodVolumes,
    run,
    wait_until,
)
from tests.server.real_cli import docker
from tests.server.test_entrypoint import BASE_ENV, SETUP_COMPLETE, SIGN_IN, StartServer, start_server, started

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

__all__ = ["start_server"]  # the fixture

pytestmark = pytest.mark.docker

SCRIPT = (REPO_ROOT / "charts" / "klaude" / "files" / "dockerd.sh").read_text()
IMAGE = "example/app:1"
# The sidecar's busybox as an image.
MAKE_IMAGE = f"tar -C / -c bin usr/bin lib/ld-musl-* lib/libc.musl-* | docker import - {IMAGE}"
# An overlay pod network's, below the 1500 Docker assumes.
MTU = "1400"
PROJECT = f"{HOME}/workspace/project"
(DOCKER_RUN_MOUNT,) = [mount for mount in DOCKER_MOUNTS if mount[0] == "docker-run"]
WITH_DOCKER = ("-e", f"DOCKER_HOST={DOCKER_HOST}")


def dind_image() -> str:
    image = yaml.safe_load(VALUES.read_text())["docker"]["image"]
    return f"{image['repository']}:{image['tag']}@{image['digest']}"


class Sidecar:
    """The chart's Docker sidecar, on a network of its own, with the cgroups of the whole machine in view, as Kubernetes
    gives a privileged container, and a file mounted over one of /sys, as kind does in every container."""

    def __init__(self, volumes: PodVolumes, options: Sequence[str]) -> None:
        self.name = f"klaude-test-docker-{uuid.uuid4().hex[:12]}"
        docker("network", "create", "--opt", f"com.docker.network.driver.mtu={MTU}", self.name)
        docker(
            *("run", "-d", "--name", self.name, "--network", self.name, "--privileged", "--cgroupns", "host"),
            *("-v", "/dev/null:/sys/kernel/uevent_seqnum:ro"),
            *(*volumes.mount_options([mount for mount in DOCKER_MOUNTS if mount != DOCKER_DATA_MOUNT]), *options),
            *(dind_image(), "/bin/sh", "-c", SCRIPT),
            timeout=300,
        )

    def sh(self, script: str) -> str:
        return docker("exec", self.name, "sh", "-ec", script, timeout=120)

    def log(self) -> str:
        result = subprocess.run(["docker", "logs", self.name], capture_output=True, text=True, check=True)
        return result.stdout + result.stderr

    def answers(self) -> bool:
        asked = ["docker", "exec", self.name, "docker", "version"]
        return subprocess.run(asked, capture_output=True, check=False).returncode == 0

    def ready(self) -> None:
        assert wait_until(lambda: self.answers() or None, 60), self.log()

    def remove(self) -> None:
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True, check=False)
        subprocess.run(["docker", "network", "rm", self.name], capture_output=True, check=False)


class Pod:
    """The sidecar, answering, and a server container to use it from."""

    def __init__(self, image: str, volumes: PodVolumes, options: Sequence[str]) -> None:
        self.sidecar = Sidecar(volumes, options)
        self.name = f"klaude-test-docker-server-{uuid.uuid4().hex[:12]}"
        docker(
            *("run", "-d", "--name", self.name, "--network", f"container:{self.sidecar.name}", *WITH_DOCKER),
            *(*volumes.server_options(), *volumes.mount_options([DOCKER_RUN_MOUNT]), image, "sleep", "infinity"),
        )
        self.sidecar.ready()
        self.sidecar.sh(MAKE_IMAGE)

    def run(self, script: str) -> subprocess.CompletedProcess[str]:
        """Runs script as a session would, in its folder."""
        command = ["docker", "exec", self.name, "bash", "-ec", f"mkdir -p {PROJECT} && cd {PROJECT}\n{script}"]
        return subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)

    def sh(self, script: str) -> str:
        result = self.run(script)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    def remove(self) -> None:
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True, check=False)
        self.sidecar.remove()


@pytest.fixture(scope="module")
def pod(server_image: str) -> Iterator[Pod]:
    volumes = PodVolumes(server_image, ("docker-run", "docker-data"))
    pod = Pod(server_image, volumes, volumes.mount_options([DOCKER_DATA_MOUNT]))
    yield pod
    pod.remove()
    volumes.remove()


def test_a_container_works_in_the_sessions_folder(pod: Pod) -> None:
    pod.sh(f'docker run --rm -v "$PWD:/w" {IMAGE} /bin/sh -c "mkdir /w/made && echo x >/w/made/file"')

    # The session's own, so that it and klaude can remove them.
    assert pod.sh("stat -c %u:%g made made/file && rm -r made") == "10001:10001\n10001:10001\n"


def test_only_docker_deletes_what_a_container_made_as_another_user(pod: Pod) -> None:
    """As a database image does with its data folder; README.md says how to delete it."""
    pod.sh(f'docker run --rm -v "$PWD:/w" {IMAGE} /bin/sh -c "mkdir /w/data; chown 999 /w/data; chmod 700 /w/data"')
    assert pod.sh("stat -c %u data") == "100998\n"
    assert pod.run("chmod u+w data").returncode != 0

    pod.sh(f"docker run --rm -v \"$PWD:/trash\" {IMAGE} sh -c 'rm -rf /trash/*'")

    assert pod.sh("ls") == ""


def test_build_and_compose(pod: Pod) -> None:
    pod.sh(f"echo context >copied && printf 'FROM {IMAGE}\\nCOPY copied /\\nRUN cat /copied >/built\\n' >Dockerfile")
    pod.sh("""cat >compose.yaml <<'END'
services:
  app:
    build: .
    command: ["/bin/sh", "-c", "cat /built /sys/class/net/eth0/mtu >/w/composed"]
    volumes: ["./:/w"]
END""")

    pod.sh("docker compose up --build --exit-code-from app && docker compose down")

    assert pod.sh("cat composed") == f"context\n{MTU}\n"


def test_containers_take_the_pod_networks_mtu(pod: Pod) -> None:
    assert pod.sh(f"docker run --rm {IMAGE} /bin/cat /sys/class/net/eth0/mtu") == f"{MTU}\n"


def test_a_published_port_is_on_the_sessions_localhost(pod: Pod) -> None:
    web = f'docker run -d --rm -p 18080:80 -v "$PWD:/w" {IMAGE} /bin/busybox nc -lk -p 80 -e /bin/echo hello'
    identifier = pod.sh(web).strip()

    answered = pod.sh("curl -s --http0.9 --retry 10 --retry-all-errors --retry-delay 1 http://localhost:18080/")

    pod.sh(f"docker rm -f {identifier}")
    assert answered == "hello\n"


def test_a_container_reaches_neither_the_sign_in_nor_roots_files(pod: Pod) -> None:
    pod.sh(f"echo secret >{CONFIG_DIR}/.credentials.json")
    pod.sidecar.sh("umask 077; echo secret >/only-root")

    assert pod.sh(f"docker run --rm -v {CONFIG_DIR}:/c {IMAGE} /bin/ls -A /c") == ""
    result = pod.run(f"docker run --rm -v /:/host {IMAGE} /bin/cat /host/only-root")
    assert result.returncode != 0
    assert "Permission denied" in result.stderr


def test_containers_are_within_the_sidecars_limits(pod: Pod) -> None:
    identifier = pod.sh(f"docker run -d --rm {IMAGE} /bin/sleep 60").strip()
    of_dockerd, of_the_container = pod.sidecar.sh(
        f"cat /proc/1/cgroup /proc/$(docker inspect -f '{{{{.State.Pid}}}}' {identifier})/cgroup"
    ).splitlines()
    pod.sh(f"docker rm -f {identifier}")

    own = of_dockerd.removesuffix("/init")
    assert own != of_dockerd
    assert of_the_container.startswith(f"{own}/")


@pytest.fixture
def block_device(server_image: str) -> Iterator[str]:
    """A raw disk of 300 MB on the Docker host, as a Block volume gives one."""
    volume = f"klaude-test-disk-{uuid.uuid4().hex[:12]}"
    privileged = (
        "run",
        "--rm",
        "--privileged",
        "--user",
        "0",
        "-v",
        "/dev:/dev",
        "-v",
        f"{volume}:/disk",
        server_image,
    )
    device = docker(*privileged, "sh", "-ec", "truncate -s 300M /disk/file && losetup --find --show /disk/file").strip()
    yield device
    docker(*privileged, "losetup", "--detach", device)
    docker("volume", "rm", "-f", volume)


def test_a_raw_volume_is_formatted_and_a_full_one_stops_no_docker(server_image: str, block_device: str) -> None:
    device = ("--device", f"{block_device}:{DOCKER_DEVICE}")
    formatted = run(
        server_image,
        *DOCKER_DISK_COMMAND,
        env={},
        volumes={},
        extra=("--user", "0:0", "--cap-drop", "ALL", "--read-only", *device),
    )
    assert formatted.returncode == 0, formatted.stderr
    volumes = PodVolumes(server_image, ("docker-run",))
    pod = Pod(server_image, volumes, device)
    try:
        full = pod.run(f"docker run --name full {IMAGE} /bin/dd if=/dev/zero of=/fill bs=1M count=400")
        assert full.returncode != 0
        assert "No space left on device" in full.stderr

        assert pod.sidecar.answers()
        pod.sh("docker rm full")
        assert pod.sh(f"docker run --rm {IMAGE} /bin/echo again") == "again\n"
    finally:
        pod.remove()
        volumes.remove()


# -- the entrypoint's wait ---------------------------------------------------------------------------------------------


def test_the_servers_start_once_a_late_docker_answers(server_image: str, start_server: StartServer) -> None:
    volumes = PodVolumes(server_image, ("docker-run", "docker-data"))
    sidecar = None
    try:
        server = start_server(
            env={**BASE_ENV, "DOCKER_HOST": DOCKER_HOST},
            setup=SIGN_IN,
            extra=(*RUN_VOLUME, *volumes.mount_options([DOCKER_RUN_MOUNT])),
        )
        assert wait_until(lambda: SETUP_COMPLETE in server.logs() or None, 20), server.logs()
        assert server.remote_control_call() is None

        sidecar = Sidecar(volumes, volumes.mount_options([DOCKER_DATA_MOUNT]))

        assert wait_until(lambda: "klaude-entrypoint: Docker " in server.logs() or None, 60), sidecar.log()
        version = sidecar.sh("docker version --format '{{.Server.Version}}'").strip()
        assert f"klaude-entrypoint: Docker {version} is ready" in server.logs()
        started(server)
    finally:
        if sidecar:
            sidecar.remove()
        volumes.remove()


@pytest.mark.parametrize("directory", ["tmpfs", "missing"])
def test_the_servers_start_without_a_docker_that_never_answers(server_image: str, directory: str) -> None:
    """The entrypoint's own functions, with a limit shorter than its 60 seconds."""
    script = """eval "$(sed -n '/^[a-z_]*() {$/,/^}$/p' /usr/local/bin/klaude-entrypoint)"
docker_dir=/run/klaude-docker
wait_for_docker 2
echo went on"""
    extra = ("--tmpfs", "/run/klaude-docker:uid=10001") if directory == "tmpfs" else ()

    result = run(
        server_image,
        "bash",
        "-euo",
        "pipefail",
        "-c",
        script,
        env={"DOCKER_HOST": DOCKER_HOST},
        volumes={},
        extra=extra,
    )

    assert result.stdout == ("klaude-entrypoint: Docker is not answering; sessions start without it\nwent on\n"), (
        result.stderr
    )


def test_a_docker_that_is_not_the_charts_is_not_waited_for(start_server: StartServer) -> None:
    server = start_server(env={**BASE_ENV, "DOCKER_HOST": "tcp://docker.example.com:2376"}, setup=SIGN_IN)

    started(server)

    assert "Docker" not in server.logs()
