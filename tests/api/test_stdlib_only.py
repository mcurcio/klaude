"""The image installs nothing, so its package imports the standard library only."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

import klaude_api

PACKAGE = Path(klaude_api.__file__).parent
MODULES = sorted(PACKAGE.glob("*.py"))


def test_the_package_has_modules() -> None:
    assert len(MODULES) >= 10


@pytest.mark.parametrize("module", MODULES, ids=lambda p: p.name)
def test_every_absolute_import_is_stdlib_or_the_package(module: Path) -> None:
    tree = ast.parse(module.read_text(), filename=str(module))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module is not None:
            names.append(node.module)
    foreign = [
        name
        for name in names
        if name.split(".")[0] not in sys.stdlib_module_names and name.split(".")[0] != "klaude_api"
    ]
    assert foreign == []


@pytest.mark.parametrize("module", MODULES, ids=lambda p: p.name)
def test_every_module_states_its_responsibility(module: Path) -> None:
    docstring = ast.get_docstring(ast.parse(module.read_text()))
    assert docstring
