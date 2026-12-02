"""CI's mutation step must end when mutmut ends.

Run 46841654510 recorded a result for every mutant and still held the runner for 2 h 52 m. A
mutant that breaks the postfork hook leaves a forked test child blocked on its parent's socket;
mutmut's timeout kills its own worker, not that grandchild, which lives on with mutmut's stdout.
The gate read that stdout through a pipe and waited for an EOF that never came.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import time
from pathlib import Path

import pytest

from tests.conftest import run_in_fork

GATE = Path(__file__).resolve().parent.parent / "scripts" / "mutation_gate.py"

posix_only = pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")


def _load_gate():
    spec = importlib.util.spec_from_file_location("mutation_gate", GATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@posix_only
def test_a_fork_child_that_never_returns_is_killed_and_fails_the_test():
    started = time.monotonic()

    code = run_in_fork(lambda: time.sleep(3600) or True, timeout=1)

    assert code != 0
    assert time.monotonic() - started < 10


@posix_only
@pytest.mark.skipif(not GATE.exists(), reason="scripts/ is not shipped with the package")
# Excluded from the mutation run: the gate is not under src/intempt, so no mutant can change it.
@pytest.mark.guard
def test_the_gate_returns_when_its_command_exits_even_if_a_grandchild_keeps_stdout():
    leaver = (
        "import subprocess, sys; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        "print('mutmut finished')"
    )
    started = time.monotonic()

    code, output = _load_gate().run([sys.executable, "-c", leaver])

    assert code == 0
    assert "mutmut finished" in output
    assert time.monotonic() - started < 10
