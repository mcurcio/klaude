"""log-filter.awk, run by the image's own mawk: what of a server's terminal interface reaches the log."""

import json
import shlex
import subprocess
from pathlib import Path

import pytest

from tests.server.conftest import WRITES

pytestmark = pytest.mark.docker

# What the real `claude remote-control` printed, from its start to SIGTERM, with a working session beside the standing
# one (tests/server/fake_anthropic.py played the API, so the titles are made up).
RECORDED = (Path(__file__).parent / "fixtures" / "remote-control-session.raw").read_text()
TITLES = ("A secret title", "example-name app", "Attached")
FILTER = "mawk -W interactive -v name=app -f /usr/local/share/klaude/log-filter.awk"
UP = "\x1b[{}A\x1b[J"


def filtered(image: str, text: str, command: str = FILTER) -> list[str]:
    result = subprocess.run(
        ["docker", "run", "--rm", "-i", image, "sh", "-c", command],
        input=text,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


def test_a_recorded_session_leaves_its_events(server_image: str) -> None:
    folder = "/home/claude/workspace/app/session_00000000000000000000000004/app"
    assert filtered(server_image, RECORDED) == [
        "app: Connecting",
        "app: Connected",
        "app: [05:58:14] Shutting down 2 active sessions…",
        f"app: [05:58:14] kept worktree {folder} · uncommitted changes",
        "app: [05:58:14] Environment preserved. Restart `claude remote-control` to reconnect existing sessions.",
    ]


def test_no_title_is_printed_wherever_the_output_ends(server_image: str) -> None:
    """A killed server's last block is never erased."""
    lines = len(RECORDED.splitlines())
    every_end = f"cat >/tmp/all; for n in $(seq {lines}); do head -n $n /tmp/all | {FILTER}; done"

    printed = filtered(server_image, RECORDED, every_end)

    assert len(printed) > lines
    assert not [line for line in printed if any(title in line for title in TITLES)]


def test_a_new_state_is_printed_once_and_also_at_the_end(server_image: str) -> None:
    def block(state: str) -> str:
        return f"·|· {state} · app\n    a title\n"

    again = UP.format(2)
    text = block("Connected") + again + block("Connected") + again + block("Reconnecting") + again + block("Failed")

    assert filtered(server_image, text) == ["app: Connected", "app: Reconnecting", "app: Failed"]


def test_an_erased_line_as_wide_as_several_rows_is_not_printed(server_image: str) -> None:
    wide = "é" * 161
    text = f"an event\n·|· Connected · app\n{wide}\n{UP.format(4)}·|· Connected · app\n"

    assert filtered(server_image, text) == ["app: an event", "app: Connected"]


def test_output_that_is_never_redrawn_is_printed(server_image: str) -> None:
    assert filtered(server_image, "\x1b[31mError:\x1b[0m not signed in\r\n\nbye") == [
        "app: Error: not signed in",
        "app: bye",
    ]


def test_each_line_is_one_write(server_image: str) -> None:
    """Other writers share the log: a line written in pieces can have another's inside it."""
    [writes] = filtered(server_image, RECORDED, f"python3 -c {shlex.quote(WRITES)} {FILTER}")

    assert json.loads(writes) == [f"{line}\n" for line in filtered(server_image, RECORDED)]
