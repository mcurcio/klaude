"""The sign-in link is found in the CLI's screen, and only on an allowed host."""

from __future__ import annotations

import pytest

from klaude_api.terminal import SCREEN_TAIL_CHARS, find_login_url, screen_tail, strip_ansi
from tests.api.fake_claude import LOGIN_URL, SCREEN

PLATFORM_URL = "https://platform.claude.com/oauth/authorize?client_id=x&state=y"


def test_the_real_screen_gives_the_url() -> None:
    assert find_login_url(SCREEN) == LOGIN_URL


def test_an_osc8_link_ended_by_esc_backslash_is_found() -> None:
    raw = f"visit: \x1b]8;;{LOGIN_URL}\x1b\\here\x1b]8;;\x1b\\\n"
    assert find_login_url(raw) == LOGIN_URL


def test_a_coloured_authorize_url_after_another_https_url() -> None:
    raw = f"See https://docs.claude.com/en/docs for help.\n\x1b[1m\x1b[36m{PLATFORM_URL}\x1b[39m\x1b[22m\n"
    assert find_login_url(raw) == PLATFORM_URL


@pytest.mark.parametrize(
    "raw",
    [
        "visit: https://evil.example/oauth/authorize?x\n",
        "visit: https://claude.com@evil.example/oauth/authorize\n",
        "visit: https://claude.com:8443/oauth/authorize\n",
        "visit: \x1b]8;;https://evil.example/oauth/authorize?x\x07link\x1b]8;;\x07\n",
        "visit: https://claude.com/somewhere/else\n",
        "visit: http://claude.com/cai/oauth/authorize\n",
        "Opening browser to sign in…\nPaste code here if prompted > ",
    ],
)
def test_no_allowed_url_gives_none(raw: str) -> None:
    assert find_login_url(raw) is None


@pytest.mark.parametrize("cut", [40, 70, len(PLATFORM_URL) - 1, len(PLATFORM_URL)])
def test_a_link_the_output_has_not_finished_is_not_found_yet(cut: int) -> None:
    # The CLI's write can be split across pipe reads: a URL running to the end
    # of the output so far may be a prefix of the real link.
    assert find_login_url(f"visit: {PLATFORM_URL[:cut]}") is None
    assert find_login_url(f"visit: {PLATFORM_URL}\n") == PLATFORM_URL


def test_an_osc8_link_without_its_terminator_is_not_found_yet() -> None:
    assert find_login_url(f"visit: \x1b]8;;{LOGIN_URL[:60]}") is None


def test_strip_ansi_removes_escapes_and_controls_but_keeps_newlines() -> None:
    raw = "\x1b[31mred\x1b[0m\r\n\x1b]0;title\x07\x1b]8;;https://x\x1b\\t\x1b=ab\x00c\tz\x9b\n"
    assert strip_ansi(raw) == "red\ntabcz\n"


def test_strip_ansi_removes_the_osc8_target() -> None:
    assert LOGIN_URL not in strip_ansi(f"\x1b]8;;{LOGIN_URL}\x07link\x1b]8;;\x07")


def test_screen_tail_is_stripped_and_bounded() -> None:
    raw = "x" * (SCREEN_TAIL_CHARS + 10) + "\x1b[31mend\x1b[0m"
    tail = screen_tail(raw)
    assert len(tail) == SCREEN_TAIL_CHARS
    assert tail.endswith("xend")
    assert "\x1b" not in tail
