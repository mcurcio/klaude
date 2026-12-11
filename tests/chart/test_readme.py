"""The two READMEs against the chart: the values table names the values there are, and every example renders."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import pytest
import yaml

from tests.chart.conftest import CHART, render
from tests.server.conftest import REPO_ROOT

if TYPE_CHECKING:
    from collections.abc import Iterator

EXAMPLES = [
    pytest.param(example, id=f"{readme}-{number}")
    for readme in ("README.md", "charts/klaude/README.md")
    for number, example in enumerate(
        re.findall(r"^```yaml\n(.*?)^```$", (REPO_ROOT / readme).read_text(), re.M | re.S), 1
    )
]


def _leaves(values: dict[str, object], prefix: str = "") -> Iterator[str]:
    """Each key that holds a value of its own. A `resources` is one value: a Kubernetes object."""
    for key, value in values.items():
        if isinstance(value, dict) and value and key != "resources":
            yield from _leaves(value, f"{prefix}{key}.")
        else:
            yield prefix + key


def test_the_values_table_has_a_row_for_each_value_and_no_other() -> None:
    table = (CHART / "README.md").read_text().partition("\n## Values\n")[2].partition("\n## ")[0]
    rows = re.findall(r"^\| `([^`]+)` \|", table, re.M)
    assert sorted(rows) == sorted(_leaves(yaml.safe_load((CHART / "values.yaml").read_text())))


@pytest.mark.parametrize("example", EXAMPLES)
def test_each_example_renders(example: str) -> None:
    assert render(yaml.safe_load(example))
