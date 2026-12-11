"""Helpers that render the real chart with `helm template` (helm on PATH; no cluster)."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

if TYPE_CHECKING:
    from collections.abc import Mapping

CHART = Path(__file__).resolve().parents[2] / "charts" / "klaude"


def _helm_template(
    values: Mapping[str, object] | None, release: str, namespace: str, chart: Path = CHART
) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory() as tmp:
        values_file = Path(tmp) / "values.yaml"
        values_file.write_text(yaml.safe_dump(dict(values or {})))
        return subprocess.run(
            ["helm", "template", release, str(chart), "--namespace", namespace, "--values", str(values_file)],
            capture_output=True,
            text=True,
            check=False,
        )


def render(
    values: Mapping[str, object] | None = None, *, release: str = "t", namespace: str = "default"
) -> list[dict[str, Any]]:
    """The chart's objects for these values; fails the test when helm template fails."""
    result = _helm_template(values, release, namespace)
    if result.returncode != 0:
        pytest.fail(f"helm template failed ({result.returncode}):\n{result.stderr}")
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def render_error(values: Mapping[str, object]) -> str:
    """Asserts helm template refuses these values; returns its stderr."""
    result = _helm_template(values, "t", "default")
    assert result.returncode != 0, f"helm template accepted {dict(values)!r}"
    return result.stderr


def notes(values: Mapping[str, object] | None = None) -> str:
    """What `helm install` prints for these values. Only an install prints it, and that asks a cluster for its version:
    so NOTES.txt is rendered here as the content of an object, in a copy of the chart."""
    with tempfile.TemporaryDirectory() as tmp:
        chart = Path(shutil.copytree(CHART, Path(tmp) / "klaude"))
        text = (chart / "templates" / "NOTES.txt").read_text()
        (chart / "templates" / "notes.yaml").write_text(
            f'{{{{ define "notes" }}}}{text}{{{{ end }}}}kind: Notes\ntext: {{{{ include "notes" . | toJson }}}}\n'
        )
        result = _helm_template(values, "t", "default", chart)
    assert result.returncode == 0, result.stderr
    (found,) = by_kind([doc for doc in yaml.safe_load_all(result.stdout) if doc], "Notes")
    rendered: str = found["text"]
    return rendered


def by_kind(docs: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    """The rendered objects of one kind."""
    return [doc for doc in docs if doc["kind"] == kind]
