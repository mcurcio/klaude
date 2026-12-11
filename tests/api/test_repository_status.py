"""The repositories' status files, which the sessions could write too: only what klaude-checkout writes counts."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from klaude_api.repository_status import DirectoryRepositoryStatusSource, RepositoryStatus

if TYPE_CHECKING:
    from pathlib import Path

GOOD = '{"ready": true, "kept": 2}\n'


def test_reads_each_repository_sorted_by_name(tmp_path: Path) -> None:
    (tmp_path / "docs.json").write_text('{"ready": false, "kept": 0}')
    (tmp_path / "app.v2.json").write_text(GOOD)
    (tmp_path / "broken.json").write_text('{"ready": false, "kept": null}')
    longest = "a" * 63
    (tmp_path / f"{longest}.json").write_text(GOOD)
    assert DirectoryRepositoryStatusSource(tmp_path).read() == (
        RepositoryStatus(longest, True, 2),
        RepositoryStatus("app.v2", True, 2),
        RepositoryStatus("broken", False, None),
        RepositoryStatus("docs", False, 0),
    )


NOT_A_STATUS = {
    "truncated": '{"ready": true, "ke',
    "empty": "",
    "negative": '{"ready": true, "kept": -1}',
    "huge number": '{"ready": true, "kept": 1%s}' % ("0" * 400),
    "kept a fraction": '{"ready": true, "kept": 1.5}',
    "kept a boolean": '{"ready": true, "kept": true}',
    "ready a number": '{"ready": 1, "kept": 1}',
    "no ready": '{"kept": 1}',
    "a list": "[true, 1]",
    "deeply nested": "[" * 4096,
    "too large": GOOD + " " * 4096,
    "not UTF-8": b'{"ready": true, "kept": 1, "\xff": 1}',
}


@pytest.mark.parametrize("content", NOT_A_STATUS.values(), ids=NOT_A_STATUS.keys())
def test_leaves_out_a_file_that_is_no_status(tmp_path: Path, content: str | bytes) -> None:
    (tmp_path / "bad.json").write_bytes(content if isinstance(content, bytes) else content.encode())
    (tmp_path / "good.json").write_text(GOOD)
    assert DirectoryRepositoryStatusSource(tmp_path).read() == (RepositoryStatus("good", True, 2),)


@pytest.mark.parametrize("name", ['a"} 1', "a b", "a\nb", ".hidden", "a" * 64, "+a", "é"])
def test_leaves_out_a_name_that_is_no_repositorys(tmp_path: Path, name: str) -> None:
    (tmp_path / f"{name}.json").write_text(GOOD)
    (tmp_path / "other.txt").write_text(GOOD)
    assert DirectoryRepositoryStatusSource(tmp_path).read() == ()


def test_reads_regular_files_only(tmp_path: Path) -> None:
    """A link could name any file the API can read; a FIFO would never end."""
    directory = tmp_path / "status"
    directory.mkdir()
    (tmp_path / "elsewhere").write_text(GOOD)
    (directory / "link.json").symlink_to(tmp_path / "elsewhere")
    (directory / "folder.json").mkdir()
    os.mkfifo(directory / "fifo.json")
    assert DirectoryRepositoryStatusSource(directory).read() == ()
    # Nor a directory put in the place of its own.
    (directory / "app.json").write_text(GOOD)
    (tmp_path / "other").symlink_to(directory)
    assert DirectoryRepositoryStatusSource(tmp_path / "other").read() == ()


def test_reads_a_bounded_number_of_files(tmp_path: Path) -> None:
    for number in range(300):
        (tmp_path / f"r{number}.json").write_text(GOOD)
    assert len(DirectoryRepositoryStatusSource(tmp_path).read()) == 256


def test_an_unreadable_file_or_directory_is_none(tmp_path: Path) -> None:
    assert DirectoryRepositoryStatusSource(tmp_path / "missing").read() == ()
    (tmp_path / "app.json").write_text(GOOD)
    (tmp_path / "app.json").chmod(0)
    if os.geteuid() != 0:
        assert DirectoryRepositoryStatusSource(tmp_path).read() == ()
