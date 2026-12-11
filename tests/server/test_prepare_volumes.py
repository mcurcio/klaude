"""klaude-prepare-volumes, run inside the server image as the chart's first init container."""

import pytest

from tests.server.conftest import SERVER_MOUNTS, run

pytestmark = pytest.mark.docker

VOLUMES = ("--read-only", "--tmpfs", "/volumes/config:uid=10001,gid=10001")
WORKSPACE = ("--tmpfs", "/volumes/workspace:uid=10001,gid=10001")


def prepare(image: str, script: str, *extra: str) -> list[str]:
    """Runs script, in which `prepare` is the command under test; its output lines."""
    result = run(
        image, "sh", "-ec", f"prepare() {{ klaude-prepare-volumes; }}\n{script}", env={}, volumes={}, extra=extra
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.splitlines()


def test_every_mounted_sub_path_and_mount_point_is_made(server_image: str) -> None:
    found = prepare(
        server_image, "prepare; cd /volumes; find . -mindepth 2 -type d -printf '%m %P\\n'", *VOLUMES, *WORKSPACE
    )

    made = set(found)
    for volume, sub_path, _ in SERVER_MOUNTS:
        if sub_path:
            assert f"700 {volume}/{sub_path}" in made
    # What the nested mounts are mounted on.
    assert "700 workspace/.claude" in made
    assert "700 workspace/workspace" in made
    for _, sub_path, _ in SERVER_MOUNTS:
        if sub_path.startswith(".klaude/claude/"):
            assert f"700 config/.claude/{sub_path.rpartition('/')[2]}" in made


def test_a_second_run_changes_nothing_even_on_a_full_volume(server_image: str) -> None:
    full = ("--tmpfs", "/volumes/workspace:uid=10001,gid=10001,size=1m")
    script = """prepare
echo kept >/volumes/workspace/.klaude/tmp/file
chmod 0755 /volumes/config/.claude
dd if=/dev/zero of=/volumes/workspace/fill bs=64k 2>/dev/null || true
find /volumes -printf '%m %T@ %p\\n' | sort >/dev/shm/before
prepare
find /volumes -printf '%m %T@ %p\\n' | sort | cmp - /dev/shm/before
cat /volumes/workspace/.klaude/tmp/file"""

    assert prepare(server_image, script, *VOLUMES, *full) == ["kept"]


def test_what_is_no_directory_is_moved_aside(server_image: str) -> None:
    script = """cd /volumes/workspace
mkdir elsewhere && ln -s elsewhere .klaude
echo mine >workspace
prepare >&2
[ -d .klaude ] && [ ! -L .klaude ] && [ -d workspace ]
[ -z "$(ls -A elsewhere)" ]
cat workspace.replaced-*
readlink .klaude.replaced-*"""

    assert prepare(server_image, script, *VOLUMES, *WORKSPACE) == ["mine", "elsewhere"]


def test_a_path_that_cannot_be_made_is_named(server_image: str) -> None:
    read_only = ("--tmpfs", "/volumes/workspace:ro,uid=10001,gid=10001")

    result = run(server_image, "klaude-prepare-volumes", env={}, volumes={}, extra=(*VOLUMES, *read_only))

    assert result.returncode == 1
    assert "could not make /volumes/workspace/workspace" in result.stderr
