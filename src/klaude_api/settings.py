"""The server's settings, read once from the process environment.

The server itself has no HOME: the Claude Code home is a setting given only
to the CLI it runs when sign-in is on. An error names the variable, never its
value.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from ipaddress import ip_address
from pathlib import Path
from typing import TYPE_CHECKING, Final

from klaude_api import (
    ENV_ALLOWED_HOSTS,
    ENV_CLAUDE_BIN,
    ENV_CLAUDE_CONFIG_DIR,
    ENV_CLAUDE_HOME,
    ENV_METRICS_PORT,
    ENV_POD_IPS,
    ENV_PORT,
    ENV_READY_SCRIPT,
    ENV_REPOSITORY_STATUS_DIR,
    ENV_SETUP_SIGNAL_DIR,
    ENV_SIGN_IN,
    ENV_SIGN_IN_EMAIL,
)
from klaude_api.web import HostAllowlist

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ["Settings", "SettingsError", "SignInSettings"]

_MAX_PORT: Final = 65535
_SIGN_IN_ON: Final = "true"
_SIGN_IN_OFF: Final = "false"
_MAX_EMAIL_CHARS: Final = 254  # RFC 5321's longest path, without its angle brackets
# One address, as HTML's <input type=email> defines it, but never starting with '-': it becomes an argument of the CLI.
# The chart's values.schema.json holds the same pattern.
_LABEL: Final = "[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_EMAIL: Final = re.compile(rf"(?!-)[A-Za-z0-9.!#$%&'*+/=?^_`{{|}}~-]+@{_LABEL}(\.{_LABEL})*")


class SettingsError(ValueError):
    """Names the variable, never its value."""


def _required(environ: Mapping[str, str], name: str) -> str:
    value = environ.get(name)
    if not value:
        raise SettingsError(f"{name} is not set")
    return value


def _absolute_path(environ: Mapping[str, str], name: str) -> Path:
    path = Path(_required(environ, name))
    if not path.is_absolute():
        raise SettingsError(f"{name} must be an absolute path")
    return path


def _optional_path(environ: Mapping[str, str], name: str) -> Path | None:
    """An absolute path, or None when the variable is absent or empty."""
    return _absolute_path(environ, name) if environ.get(name) else None


def _port(environ: Mapping[str, str], name: str) -> int:
    raw = _required(environ, name)
    # Digits only: int() would also take signs, spaces and underscores.
    if not (raw.isascii() and raw.isdigit()):
        raise SettingsError(f"{name} must be an integer")
    port = int(raw)
    if not 1 <= port <= _MAX_PORT:
        raise SettingsError(f"{name} must be between 1 and {_MAX_PORT}")
    return port


def _list(environ: Mapping[str, str], name: str) -> list[str]:
    """A comma-separated variable's entries; [] when absent or empty. An empty entry is an error."""
    raw = environ.get(name, "")
    if not raw:
        return []
    entries = raw.split(",")
    if not all(entries):
        raise SettingsError(f"{name} has an empty entry")
    return entries


def _allowed_hosts(environ: Mapping[str, str]) -> HostAllowlist:
    pod_ips = _list(environ, ENV_POD_IPS)
    hosts = _list(environ, ENV_ALLOWED_HOSTS)
    try:
        for ip in pod_ips:
            ip_address(ip)
    except ValueError:
        raise SettingsError(f"{ENV_POD_IPS} must be IP addresses") from None
    try:
        return HostAllowlist.of(pod_ips + hosts)
    except ValueError:
        raise SettingsError(f"{ENV_ALLOWED_HOSTS} must be DNS names or IP addresses, without a port") from None


def _email(environ: Mapping[str, str]) -> str | None:
    email = environ.get(ENV_SIGN_IN_EMAIL, "")
    if not email:
        return None
    if len(email) > _MAX_EMAIL_CHARS or not _EMAIL.fullmatch(email):
        raise SettingsError(f"{ENV_SIGN_IN_EMAIL} must be one email address, without spaces or a line break")
    return email


def _sign_in(environ: Mapping[str, str]) -> SignInSettings | None:
    raw = environ.get(ENV_SIGN_IN, _SIGN_IN_OFF)
    if raw == _SIGN_IN_OFF:
        return None
    if raw != _SIGN_IN_ON:
        raise SettingsError(f"{ENV_SIGN_IN} must be '{_SIGN_IN_ON}' or '{_SIGN_IN_OFF}'")
    return SignInSettings(claude_bin=_absolute_path(environ, ENV_CLAUDE_BIN), email=_email(environ))


@dataclass(frozen=True)
class SignInSettings:
    """What the sign-in routes need: present only when the installer enables them."""

    claude_bin: Path  # absolute
    # What Claude's login page is pre-filled with. Out of the repr, so nothing that prints the settings shows it.
    email: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Settings:
    """What the server needs to run."""

    port: int  # 1..65535
    metrics_port: int  # 1..65535, != port
    ready_script: Path  # absolute
    # Absolute; the home the sign-in's CLI runs with. The server itself has no HOME.
    claude_home: Path
    # Absolute; Claude Code's state directory, given to the ready script and the CLI as CLAUDE_CONFIG_DIR.
    claude_config_dir: Path
    sign_in: SignInSettings | None  # None: the sign-in routes are not registered
    # The Host names both listeners answer for besides loopback: the pod's IPs and the allowed hosts.
    allowed_hosts: HostAllowlist
    # Absolute; where the server records each repository's status. None: no repository metrics.
    repository_status_dir: Path | None
    # Absolute; where the API tells the server a sign-in ended (a memory volume). None: no signal.
    setup_signal_dir: Path | None

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> Settings:
        """Raises SettingsError for a missing or empty required variable, a
        port that is not ASCII digits or is out of range, equal ports, a
        non-absolute path (ENV_REPOSITORY_STATUS_DIR and ENV_SETUP_SIGNAL_DIR
        may also be absent or empty), a sign-in value other than exactly
        'true' or 'false', or sign-in 'true' without an
        absolute ENV_CLAUDE_BIN, an ENV_POD_IPS entry that is not an IP
        address, or an ENV_ALLOWED_HOSTS entry that is not a DNS name or an IP
        address (an empty entry in either), or an ENV_SIGN_IN_EMAIL that is
        not one email address. ENV_CLAUDE_BIN and ENV_SIGN_IN_EMAIL are read
        only when sign-in is 'true'. Never reads HOME."""
        port = _port(environ, ENV_PORT)
        metrics_port = _port(environ, ENV_METRICS_PORT)
        if metrics_port == port:
            raise SettingsError(f"{ENV_METRICS_PORT} must differ from {ENV_PORT}")
        return cls(
            port=port,
            metrics_port=metrics_port,
            ready_script=_absolute_path(environ, ENV_READY_SCRIPT),
            claude_home=_absolute_path(environ, ENV_CLAUDE_HOME),
            claude_config_dir=_absolute_path(environ, ENV_CLAUDE_CONFIG_DIR),
            sign_in=_sign_in(environ),
            allowed_hosts=_allowed_hosts(environ),
            repository_status_dir=_optional_path(environ, ENV_REPOSITORY_STATUS_DIR),
            setup_signal_dir=_optional_path(environ, ENV_SETUP_SIGNAL_DIR),
        )
