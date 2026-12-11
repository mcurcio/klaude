"""DirectorySetupSignal renames one file into place per change, and never fails its caller."""

from __future__ import annotations

from typing import TYPE_CHECKING

from klaude_api.setup_signal import SIGNAL_FILE, DirectorySetupSignal

if TYPE_CHECKING:
    from pathlib import Path


def test_each_change_renames_a_new_file_into_place(tmp_path: Path) -> None:
    lines: list[str] = []
    signal = DirectorySetupSignal(tmp_path, log=lines.append)

    signal.changed()
    first = (tmp_path / SIGNAL_FILE).stat().st_ino
    signal.changed()

    # Only the one file, never a temporary one left behind; a new file each time, so each is its own moved_to event.
    assert [path.name for path in tmp_path.iterdir()] == [SIGNAL_FILE]
    assert (tmp_path / SIGNAL_FILE).stat().st_ino != first
    assert lines == []


def test_without_a_directory_it_logs_once_and_carries_on() -> None:
    lines: list[str] = []
    signal = DirectorySetupSignal(None, log=lines.append)

    signal.changed()
    signal.changed()

    assert lines == ["no setup signal directory: the server sees a sign-in only through its own file events"]


def test_a_missing_directory_is_logged_once_and_never_raises(tmp_path: Path) -> None:
    lines: list[str] = []
    signal = DirectorySetupSignal(tmp_path / "missing", log=lines.append)

    signal.changed()
    signal.changed()

    assert lines == ["cannot signal the server (FileNotFoundError)"]
    assert not (tmp_path / "missing").exists()
