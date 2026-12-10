"""Pure text functions over the Claude Code CLI's output.

Strips terminal escapes, finds the sign-in link and keeps a bounded tail for
error details, without any email address. The link is the one thing the page shows from the CLI that a
session could forge (it can write the CLI's settings), so only a URL on the
pinned binary's own sign-in hosts is ever returned.
"""

from __future__ import annotations

import re
from typing import Final
from urllib.parse import urlsplit

__all__ = ["LOGIN_HOSTS", "SCREEN_TAIL_CHARS", "find_login_url", "screen_tail", "strip_ansi"]

SCREEN_TAIL_CHARS: Final = 2000

# The hosts compiled into the Claude Code release the chart defaults to, plus claude.ai:
#   https://claude.com/cai/oauth/authorize and https://platform.claude.com/oauth/authorize.
# tracer.sh fails when the real link's host is not in this set.
LOGIN_HOSTS: Final[frozenset[str]] = frozenset({"claude.com", "claude.ai", "platform.claude.com"})

_LOGIN_PATH: Final = "/oauth/authorize"

# OSC: ESC ] ... ended by BEL or ESC \ (the string terminator).
_OSC: Final = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
# OSC 8 hyperlink: ESC ] 8 ; params ; target ST. The target is group 1.
_OSC8: Final = re.compile(r"\x1b\]8;[^;\x07\x1b]*;([^\x07\x1b]*)(?:\x07|\x1b\\)")
# CSI: ESC [ parameter bytes, intermediate bytes, one final byte.
_CSI: Final = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
# Any other escape: ESC and the one byte after it.
_ESC_PAIR: Final = re.compile(r"\x1b[\x20-\x7e]?")
# Every C0 and C1 control character and DEL, except the newline.
_CONTROL: Final = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")
# An https URL ends at whitespace, a quote, '<' or '>', and only a URL followed by one
# of them counts: at the end of the output so far, the CLI may not have written all of it.
_HTTPS_URL: Final = re.compile(r"https://[^\s\"'<>\x1b\x07]+(?=[\s\"'<>])")


# A word of the output, and an email address in one, plain or percent-encoded (a link's login_hint).
_WORD: Final = re.compile(r"[^\s\"<>]+")
_ADDRESS: Final = re.compile(r".(?:@|%40).")
_REDACTED: Final = "[redacted]"


def strip_ansi(text: str) -> str:
    """Removes CSI sequences, OSC sequences (ended by BEL or ESC \\), other
    two-byte ESC sequences, and every control character except \\n."""
    text = _OSC.sub("", text)
    text = _CSI.sub("", text)
    text = _ESC_PAIR.sub("", text)
    return _CONTROL.sub("", text)


def _allowed(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    # The netloc itself must be a bare allowed host: no userinfo ('@'), no
    # port (':'), no trailing dot.
    return parts.scheme == "https" and parts.netloc.lower() in LOGIN_HOSTS and _LOGIN_PATH in parts.path


def find_login_url(raw: str) -> str | None:
    """Returns the first candidate that is an allowed login URL, or None when there is none.

    Candidates, in order: every OSC 8 hyperlink target in the RAW output, then
    every https URL in strip_ansi(raw). A URL ends at whitespace, a quote,
    '<' or '>', and one that runs to the end of the output is not a candidate
    yet (a write split across reads would give a truncated link); an OSC 8
    target is complete only with its terminator. Allowed: scheme https, no userinfo, no port, host
    (lower-cased) in LOGIN_HOSTS, path containing '/oauth/authorize'.
    """
    candidates = [m.group(1) for m in _OSC8.finditer(raw)]
    candidates.extend(m.group(0) for m in _HTTPS_URL.finditer(strip_ansi(raw)))
    for url in candidates:
        if _allowed(url):
            return url
    return None


def screen_tail(raw: str) -> str:
    """The last SCREEN_TAIL_CHARS of strip_ansi(raw), with every word that holds an email address (so a sign-in
    link that carries one) replaced. Redacted before it is cut, so no part of an address survives the cut."""
    text = _WORD.sub(lambda m: _REDACTED if _ADDRESS.search(m.group()) else m.group(), strip_ansi(raw))
    return text[-SCREEN_TAIL_CHARS:]
