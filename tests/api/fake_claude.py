"""A stand-in for `claude auth login` (as a recent Claude Code release prints it),
run as a script.

It writes the real binary's screen (the link in an OSC 8 hyperlink), then
reads stdin line by line, as the real CLI does, and never echoes:

- a line without a non-empty code#state: "Invalid code. Please make sure the
  full code was copied." on stderr, and keeps reading;
- :data:`EXPECTED_CODE`: writes CLAUDE_CONFIG_DIR/.credentials.json with a
  refreshToken, prints "Login successful." and exits 0;
- any other code#state: "Login failed: invalid_grant" on stderr, exit 1.

With `--email <address>` the link carries it, percent-encoded, as login_hint,
as the real CLI's does (:func:`login_url`).

It also records its environment's names and its working directory in
HOME/child.json, so a test can check what the child was given.

Imported by the tests for its constants and :func:`write_wrapper`.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Final
from urllib.parse import quote

LOGIN_URL: Final = (
    "https://claude.com/cai/oauth/authorize?code=true&client_id=fake"
    "&response_type=code&redirect_uri=https%3A%2F%2Fplatform.claude.com%2Foauth%2Fcode%2Fcallback"
    "&scope=user%3Ainference&code_challenge=abc&code_challenge_method=S256&state=x"
)


def login_url(email: str | None = None) -> str:
    return LOGIN_URL if email is None else f"{LOGIN_URL}&login_hint={quote(email, safe='')}"


def screen(url: str) -> str:
    """The real screen: the link wrapped in an OSC 8 hyperlink (ESC ] 8 ;; url BEL)."""
    return (
        "Opening browser to sign in…\n"
        f"If the browser didn't open, visit: \x1b]8;;{url}\x07{url}\x1b]8;;\x07\n"
        "Paste code here if prompted > "
    )


SCREEN: Final = screen(LOGIN_URL)
EXPECTED_CODE: Final = "FakeAuthCode-_.~123#state-x"
SUCCESS: Final = "Login successful."
INVALID: Final = "Invalid code. Please make sure the full code was copied."
REFUSED: Final = "Login failed: invalid_grant"
CHILD_RECORD: Final = "child.json"


def write_wrapper(directory: Path) -> Path:
    """`#!/bin/sh exec <sys.executable> <fake_claude.py> "$@"`, executable."""
    wrapper = directory / "claude"
    wrapper.write_text(f'#!/bin/sh\nexec {sys.executable} {Path(__file__).resolve()} "$@"\n')
    wrapper.chmod(0o755)
    return wrapper


def main() -> int:
    home = Path(os.environ["HOME"])
    (home / CHILD_RECORD).write_text(json.dumps({"env": sorted(os.environ), "cwd": os.getcwd(), "argv": sys.argv[1:]}))
    email = sys.argv[sys.argv.index("--email") + 1] if "--email" in sys.argv else None
    sys.stdout.write(screen(login_url(email)))
    sys.stdout.flush()
    for line in sys.stdin:
        code, _, state = line.strip().partition("#")
        if not code or not state:
            print(INVALID, file=sys.stderr, flush=True)
            continue
        if line.strip() != EXPECTED_CODE:
            print(REFUSED, file=sys.stderr, flush=True)
            return 1
        credentials = Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".credentials.json"
        credentials.parent.mkdir(parents=True, exist_ok=True)
        credentials.write_text(json.dumps({"claudeAiOauth": {"refreshToken": "fake-refresh"}}))
        print(SUCCESS, flush=True)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
