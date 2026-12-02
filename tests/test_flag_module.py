"""F33: the flag code lives in its own modules and imports only the shared core.

Tracking (buffer, delivery, the client) never reaches into it and it never reaches into tracking, so
the flag modules can move to their own entry point without dragging the batcher along. ``_choose``
imports nothing from the flag evaluator either, as in intempt-node.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "intempt"
CORE = {"_config", "_errors", "_transport", "_util"}


def _intempt_imports(module: str) -> set[str]:
    tree = ast.parse((SRC / f"{module}.py").read_text())
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 1:
            found.add(node.module or "")
        elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith("intempt"):
            found.add((node.module or "").split(".", 1)[-1])
        elif isinstance(node, ast.Import):
            found.update(
                a.name.split(".", 1)[-1] for a in node.names if a.name.startswith("intempt")
            )
    return found


@pytest.mark.parametrize(
    ("module", "allowed"),
    [
        ("_flags", CORE | {"_flag_stream"}),
        ("_flag_stream", set()),
        ("_choose", CORE),
        ("_flag_surface", CORE | {"_flags"}),
        ("_flags_client", CORE | {"_flags", "_flag_surface"}),
    ],
)
def test_a_flag_module_imports_only_the_core(module, allowed):
    assert _intempt_imports(module) <= allowed


@pytest.mark.parametrize("module", ["_buffer", "_delivery", "_config", "_transport", "_util"])
def test_tracking_and_the_core_never_import_the_flag_modules(module):
    assert not _intempt_imports(module) & {"_flags", "_flag_stream", "_choose"}


def test_the_import_reader_sees_relative_imports():
    assert "_flag_stream" in _intempt_imports("_flags")
