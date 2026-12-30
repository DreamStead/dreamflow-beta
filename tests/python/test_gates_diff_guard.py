"""Acceptance tests for the diff guard trust gate (always on at every phase).

A pull request fails when it edits, deletes or renames an existing test file, touches a contract
or other untouchable path, touches a CI workflow, or edits an existing gates-package file or the
gate contract. Adding new tests and new gate modules passes. Pure-function seam; no process,
network, git or secret read.
"""

from __future__ import annotations

import importlib
import importlib.util
from typing import Any

MODULE = "reviewer.diff_guard"
UNTOUCHABLE = ["agents.md", "contracts/", "tether", "docs/rules_core.md"]


def _guard() -> Any:
    assert importlib.util.find_spec(MODULE) is not None, "reviewer.diff_guard must exist"
    return importlib.import_module(MODULE)


def test_at1_new_tests_and_new_code_pass() -> None:
    guard = _guard()
    changes = [("A", "tests/python/test_new.py"), ("M", "dreamflow/widget.py"), ("A", "reviewer/new_gate.py")]
    assert guard.verdict(changes, UNTOUCHABLE) == []


def test_at2_editing_deleting_or_renaming_an_existing_test_fails() -> None:
    guard = _guard()
    changes = [("M", "tests/python/test_a.py"), ("D", "tests/python/test_b.py"), ("R", "tests/python/test_c.py")]
    assert guard.verdict(changes, UNTOUCHABLE) == [
        "tests/python/test_a.py: existing test edited",
        "tests/python/test_b.py: existing test deleted",
        "tests/python/test_c.py: existing test renamed",
    ]


def test_at3_contract_untouchable_and_workflow_paths_fail_case_insensitively() -> None:
    guard = _guard()
    changes = [("M", "AGENTS.md"), ("A", "contracts/x.json"), ("M", ".github/workflows/ci.yml")]
    assert guard.verdict(changes, UNTOUCHABLE) == [
        "AGENTS.md: untouchable path",
        "contracts/x.json: untouchable path",
        ".github/workflows/ci.yml: CI workflow change",
    ]


def test_at4_editing_existing_gate_code_or_the_gate_contract_fails() -> None:
    guard = _guard()
    changes = [
        ("M", "reviewer/phase.py"),
        ("D", "reviewer/red_first.py"),
        ("M", "reviewer/gate_contract.json"),
    ]
    assert guard.verdict(changes, UNTOUCHABLE) == [
        "reviewer/phase.py: existing gate code changed",
        "reviewer/red_first.py: existing gate code changed",
        "reviewer/gate_contract.json: gate contract changed",
    ]


def test_at5_the_live_contract_untouchable_list_is_loaded() -> None:
    guard = _guard()
    paths = guard.untouchable()
    assert "contracts/" in paths and "agents.md" in paths
