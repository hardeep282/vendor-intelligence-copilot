"""The eval gate's free layer must not pass when the tests never ran (27 Dec 2026).

Purpose : prove how `scripts/run_eval_gate.py` reads pytest's output and exit code.
Inputs  : a pretend pytest run (output and exit code). Nothing is really executed.
Outputs : pass or fail.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

KNOWN = "tests/test_known.py::test_needs_the_data"


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "scripts" / "run_eval_gate.py"
    spec = importlib.util.spec_from_file_location("run_eval_gate_checks", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "run_eval_gate_checks", module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_KNOWN_MISSING_DATA_FAILURES", {KNOWN})
    return module


@pytest.mark.parametrize(
    ("exit_code", "stdout", "passes"),
    [
        pytest.param(0, "664 passed", True, id="all-passed"),
        pytest.param(1, f"FAILED {KNOWN} - no snapshot\n1 failed", True, id="only-known-missing"),
        pytest.param(1, "FAILED tests/test_a.py::test_b - boom", False, id="a-real-failure"),
        pytest.param(1, "", False, id="never-started"),
        pytest.param(2, "ERROR tests/test_a.py - ImportError", False, id="file-will-not-import"),
        pytest.param(5, "no tests ran", False, id="no-tests-found"),
        pytest.param(
            1,
            f"FAILED {KNOWN} - no snapshot\nERROR tests/test_a.py::test_b - boom",
            False,
            id="known-failure-hides-an-error",
        ),
    ],
)
def test_the_gate_reads_a_test_run_correctly(
    gate: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    exit_code: int,
    stdout: str,
    passes: bool,
) -> None:
    done = subprocess.CompletedProcess(args=[], returncode=exit_code, stdout=stdout, stderr="")
    monkeypatch.setattr(gate.subprocess, "run", lambda *_a, **_k: done)

    assert gate._run_deterministic_checks() is passes
