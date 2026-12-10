"""The release's pin step: the packaged chart installs the exact images the release pushed."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import yaml

from tests.chart.conftest import CHART

PIN = Path(__file__).resolve().parents[2] / ".github" / "scripts" / "pin-chart-images.sh"
SERVER = "ghcr.io/someone/klaude-server"
API = "ghcr.io/someone/klaude-api"
SERVER_DIGEST = "sha256:" + "a" * 64
API_DIGEST = "sha256:" + "b" * 64


def _pin(chart: Path, *digests: str) -> subprocess.CompletedProcess[str]:
    server_digest, api_digest = digests
    return subprocess.run(
        ["sh", str(PIN), str(chart / "values.yaml"), SERVER, server_digest, API, api_digest],
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_pinned_chart_renders_the_pushed_images(tmp_path: Path) -> None:
    chart = tmp_path / "klaude"
    shutil.copytree(CHART, chart)
    assert _pin(chart, SERVER_DIGEST, API_DIGEST).returncode == 0
    rendered = subprocess.run(
        ["helm", "template", "t", str(chart)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    (deployment,) = [d for d in yaml.safe_load_all(rendered) if d and d["kind"] == "Deployment"]
    pod = deployment["spec"]["template"]["spec"]
    images = {c["name"]: c["image"] for c in pod["initContainers"] + pod["containers"]}
    assert images["server"] == f"{SERVER}:0.0.0@{SERVER_DIGEST}"
    assert images["api"] == f"{API}:0.0.0@{API_DIGEST}"
    # Only those four lines changed: the comments and every other value are kept.
    before = (CHART / "values.yaml").read_text().splitlines()
    after = (chart / "values.yaml").read_text().splitlines()
    assert len(before) == len(after)
    assert sum(a != b for a, b in zip(before, after, strict=True)) == 4


def test_a_value_that_is_not_a_digest_is_refused(tmp_path: Path) -> None:
    chart = tmp_path / "klaude"
    shutil.copytree(CHART, chart)
    result = _pin(chart, "latest", API_DIGEST)
    assert result.returncode != 0
    assert (chart / "values.yaml").read_text() == (CHART / "values.yaml").read_text()
