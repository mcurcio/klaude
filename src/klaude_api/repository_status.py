"""Each repository's last recorded state, as the server's klaude-checkout writes it.

The API's only view of the repositories: it sees neither the code nor the
clones. The sessions run as the same user as klaude-checkout and can write
these files too, so what is read is bounded and checked, and a file that is
not exactly what klaude-checkout writes is left out.
"""

from __future__ import annotations

import json
import os
import re
import stat
from contextlib import suppress
from dataclasses import dataclass
from itertools import islice
from typing import TYPE_CHECKING, Final, Protocol

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["DirectoryRepositoryStatusSource", "RepositoryStatus", "RepositoryStatusSource"]

# <repository>.json; the chart's values.schema.json holds the same pattern for the name.
_FILE_NAME: Final = re.compile(r"([A-Za-z0-9_-][A-Za-z0-9._-]{0,62})\.json")
_MAX_BYTES: Final = 4096
_MAX_FILES: Final = 256
_MAX_KEPT: Final = 1_000_000  # far above any real count, and a number every metrics reader takes
# O_NONBLOCK: opening a FIFO must not wait for its writer.
_OPEN_FILE: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_OPEN_DIRECTORY: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY | os.O_CLOEXEC


@dataclass(frozen=True)
class RepositoryStatus:
    """One repository's last recorded state."""

    name: str  # [A-Za-z0-9_-][A-Za-z0-9._-]{0,62}, so safe as a label value
    ready: bool
    kept: int | None  # >= 0; None: klaude-checkout could not tell


class RepositoryStatusSource(Protocol):
    """Answers what state each repository was in last."""

    def read(self) -> tuple[RepositoryStatus, ...]:
        """Sorted by name. Never raises for a missing, unreadable or malformed file: it is left out."""
        ...


class DirectoryRepositoryStatusSource:
    """Reads <directory>/<name>.json: regular files only (no symlinks), at most 4 KiB each, at most 256 files."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def read(self) -> tuple[RepositoryStatus, ...]:
        """One status for each file that holds {"ready": <bool>, "kept": <number from 0, or null>}; () without the
        directory."""
        try:
            directory = os.open(self._directory, _OPEN_DIRECTORY)
        except OSError:
            return ()
        try:
            with os.scandir(directory) as entries:
                named = (match for entry in entries if (match := _FILE_NAME.fullmatch(entry.name)))
                names = sorted(match[1] for match in islice(named, _MAX_FILES))
            statuses = (_read_status(directory, name) for name in names)
            return tuple(status for status in statuses if status is not None)
        except OSError:
            return ()
        finally:
            os.close(directory)


def _read_status(directory: int, name: str) -> RepositoryStatus | None:
    # RecursionError: deeply nested JSON. ValueError covers bad JSON and bad UTF-8.
    with suppress(OSError, ValueError, RecursionError):
        match json.loads(_read_regular_file(directory, f"{name}.json")):
            case {"ready": bool(ready), "kept": None}:
                return RepositoryStatus(name, ready, None)
            case {"ready": bool(ready), "kept": int(kept)} if not isinstance(kept, bool) and 0 <= kept <= _MAX_KEPT:
                return RepositoryStatus(name, ready, kept)
    return None


def _read_regular_file(directory: int, name: str) -> bytes:
    """The file's content. Raises OSError when it does not open, ValueError when it is no regular file or too large."""
    with open(os.open(name, _OPEN_FILE, dir_fd=directory), "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError("not a regular file")
        content = file.read(_MAX_BYTES + 1)
    if len(content) > _MAX_BYTES:
        raise ValueError("too large")
    return content
