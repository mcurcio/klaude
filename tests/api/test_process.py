"""PipeLoginProcess runs the CLI on pipes, with an environment built from nothing."""

from __future__ import annotations

import json
import os
import signal
import time
from typing import TYPE_CHECKING

import pytest

from klaude_api.login import LoginCode
from klaude_api.process import PipeLoginProcess, SpawnError
from klaude_api.terminal import find_login_url
from tests.api.fake_claude import (
    CHILD_RECORD,
    EXPECTED_CODE,
    INVALID,
    LOGIN_URL,
    SUCCESS,
    login_url,
    write_wrapper,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

SENTINEL = "KLAUDE_API_TEST_SENTINEL"
WAIT_S = 10.0


def wait_for_link(process: PipeLoginProcess) -> str | None:
    end = time.monotonic() + WAIT_S
    while time.monotonic() < end:
        url = find_login_url(process.output())
        if url is not None:
            return url
        process.wait_output(end - time.monotonic())
    return None


def wait_for_text(process: PipeLoginProcess, text: str) -> bool:
    end = time.monotonic() + WAIT_S
    while time.monotonic() < end:
        if text in process.output():
            return True
        process.wait_output(end - time.monotonic())
    return False


@pytest.fixture
def spawned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[PipeLoginProcess, Path]]:
    monkeypatch.setenv(SENTINEL, "leak")
    home = tmp_path / "home"
    home.mkdir()
    process = PipeLoginProcess.spawn(write_wrapper(tmp_path), claude_home=home, claude_config_dir=home / ".claude")
    yield process, home
    process.kill()
    process.wait(WAIT_S)


def test_a_sign_in_through_pipes(spawned: tuple[PipeLoginProcess, Path]) -> None:
    process, home = spawned
    assert wait_for_link(process) == LOGIN_URL
    assert process.returncode is None

    process.write_code(LoginCode.parse(EXPECTED_CODE))

    assert process.wait(WAIT_S) == 0
    assert wait_for_text(process, SUCCESS)
    assert EXPECTED_CODE not in process.output()
    assert (home / ".claude" / ".credentials.json").exists()


def test_the_child_gets_only_its_own_environment_in_root(
    spawned: tuple[PipeLoginProcess, Path],
) -> None:
    process, home = spawned
    assert wait_for_link(process) is not None
    record = json.loads((home / CHILD_RECORD).read_text())
    assert SENTINEL not in record["env"]
    assert {"HOME", "CLAUDE_CONFIG_DIR", "PATH", "TERM", "DISABLE_AUTOUPDATER"} <= set(record["env"])
    assert record["cwd"] == "/"
    assert record["argv"] == ["auth", "login"]


def test_an_email_is_its_own_argument_and_in_the_link(tmp_path: Path) -> None:
    email = "some.one+tag@example.com"
    process = PipeLoginProcess.spawn(
        write_wrapper(tmp_path), claude_home=tmp_path, claude_config_dir=tmp_path / ".claude", email=email
    )
    try:
        assert wait_for_link(process) == login_url(email)
        record = json.loads((tmp_path / CHILD_RECORD).read_text())
        assert record["argv"] == ["auth", "login", "--email", email]
    finally:
        process.kill()
        process.wait(WAIT_S)


def test_a_malformed_line_keeps_the_cli_waiting(spawned: tuple[PipeLoginProcess, Path]) -> None:
    process, _ = spawned
    assert wait_for_link(process) is not None
    stdin = process._popen.stdin
    assert stdin is not None
    stdin.write(b"no-state-here\n")  # LoginCode would refuse it; the CLI's own check
    stdin.flush()
    assert wait_for_text(process, INVALID)
    assert process.returncode is None
    process.write_code(LoginCode.parse(EXPECTED_CODE))
    assert process.wait(WAIT_S) == 0


def test_kill_stops_the_process_group(spawned: tuple[PipeLoginProcess, Path]) -> None:
    process, _ = spawned
    assert wait_for_link(process) is not None
    process.kill()
    process.kill()  # idempotent
    assert process.wait(WAIT_S) is not None


def test_wait_output_returns_at_exit(spawned: tuple[PipeLoginProcess, Path]) -> None:
    process, _ = spawned
    assert wait_for_link(process) is not None
    process.kill()
    started = time.monotonic()
    process.wait_output(WAIT_S)
    process.wait_output(WAIT_S)
    assert time.monotonic() - started < WAIT_S / 2


def test_output_is_bounded(tmp_path: Path) -> None:
    script = tmp_path / "noisy"
    script.write_text("#!/bin/sh\nhead -c 200000 /dev/zero | tr '\\0' x\necho END\n")
    script.chmod(0o755)
    process = PipeLoginProcess.spawn(script, claude_home=tmp_path, claude_config_dir=tmp_path)
    assert process.wait(WAIT_S) == 0
    assert wait_for_text(process, "END")
    assert len(process.output().encode()) <= PipeLoginProcess.MAX_OUTPUT_BYTES


def test_a_missing_binary_is_a_spawn_error(tmp_path: Path) -> None:
    with pytest.raises(SpawnError):
        PipeLoginProcess.spawn(tmp_path / "missing", claude_home=tmp_path, claude_config_dir=tmp_path)


def test_kill_reaches_a_child_that_ignores_sigterm_after_the_cli_exits(tmp_path: Path) -> None:
    # The CLI goes on SIGTERM; a child it started ignores it and must still be
    # stopped by the SIGKILL to the group.
    script = tmp_path / "claude"
    script.write_text(
        "#!/bin/sh\n"
        # The child writes its pid only once it ignores SIGTERM.
        'sh -c \'trap "" TERM; echo $$ > "$HOME/child.pid"; exec sleep 60\' &\n'
        'while [ ! -s "$HOME/child.pid" ]; do sleep 0.05; done\n'
        "echo ready\n"
        "exec sleep 60\n"
    )
    script.chmod(0o755)
    process = PipeLoginProcess.spawn(script, claude_home=tmp_path, claude_config_dir=tmp_path)
    assert wait_for_text(process, "ready")
    child = int((tmp_path / "child.pid").read_text())
    process.kill()
    assert process.wait(WAIT_S) is not None
    end = time.monotonic() + WAIT_S
    while time.monotonic() < end:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    os.kill(child, signal.SIGKILL)
    pytest.fail("the child that ignored SIGTERM outlived kill()")
