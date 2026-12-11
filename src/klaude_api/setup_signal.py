"""Tells the server container that the sign-in may have changed.

The server waits for its sign-in on file events. A file the API writes on the
config volume reaches the server's watch only when both containers share one
kernel view of it: under a VM runtime (Kata Containers, for one) each
container's mount of a persistent volume is its own share, and no event
crosses. An in-memory volume is one file system inside the pod, so an event
does cross: the API renames one file into a directory on such a volume, and the
server's watch on it wakes the server's own check. The file says nothing: the
ready script stays the one judge of "set up".
"""

from __future__ import annotations

import os
import tempfile
import threading
from contextlib import suppress
from typing import TYPE_CHECKING, Final, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

__all__ = ["SIGNAL_FILE", "DirectorySetupSignal", "SetupSignal"]

# The one file the server's watch sees moved into place.
SIGNAL_FILE: Final = "changed"


class SetupSignal(Protocol):
    """Wakes whoever waits for the sign-in to re-check it."""

    def changed(self) -> None:
        """Never raises: a signal that cannot be given is logged, and the caller carries on."""
        ...


class DirectorySetupSignal:
    """Renames a new file into <directory>/changed for every change. With no directory, or one that cannot be written,
    it logs once and does nothing else."""

    def __init__(self, directory: Path | None, *, log: Callable[[str], None]) -> None:
        self._directory = directory
        self._log = log
        self._lock = threading.Lock()
        self._warned = False

    def changed(self) -> None:
        if self._directory is None:
            self._warn_once("no setup signal directory: the server sees a sign-in only through its own file events")
            return
        try:
            descriptor, temporary = tempfile.mkstemp(prefix=f".{SIGNAL_FILE}.", dir=self._directory)
        except OSError as exc:
            self._warn_once(f"cannot signal the server ({type(exc).__name__})")
            return
        try:
            os.close(descriptor)
            os.replace(temporary, self._directory / SIGNAL_FILE)
        except OSError as exc:
            self._warn_once(f"cannot signal the server ({type(exc).__name__})")
            with suppress(OSError):
                os.unlink(temporary)

    def _warn_once(self, line: str) -> None:
        with self._lock:
            if self._warned:
                return
            self._warned = True
        self._log(line)
