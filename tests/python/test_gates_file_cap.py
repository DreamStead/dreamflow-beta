"""Acceptance tests for the file cap + named caller trust gate (always on).

A pull request may change at most the contract file cap (4) of files, and every product module it
adds must be named by a live caller: an import in a product module a runner really invokes, or a
runner command line that runs it. A string constant, a docstring or a
``[project.scripts]`` line alone never counts. Pure-function seam; no process, network, git or
secret read.
"""

from __future__ import annotations

import importlib
import importlib.util
from typing import Any

MODULE = "reviewer.file_cap"
APP = "from conductor import widget\n\n\ndef run() -> str:\n    return widget.paint()\n"
RUNNERS = "run: python -m conductor.app\n"


def _gate() -> Any:
    assert importlib.util.find_spec(MODULE) is not None, "reviewer.file_cap must exist"
    return importlib.import_module(MODULE)


def test_at1_four_files_with_a_wired_new_module_pass() -> None:
    gate = _gate()
    changes = [("A", "conductor/widget.py"), ("A", "tests/python/test_widget.py"), ("M", "conductor/app.py")]
    sources = {"conductor/widget.py": "def paint() -> str:\n    return 'x'\n", "conductor/app.py": APP}
    assert gate.verdict(changes, sources, runners=RUNNERS, cap=4) == []


def test_at2_more_files_than_the_cap_fail() -> None:
    gate = _gate()
    changes = [("M", f"conductor/m{i}.py") for i in range(5)]
    assert gate.verdict(changes, {}, runners="", cap=4) == ["5 files changed, over the cap of 4"]


def test_at3_a_new_module_nothing_names_fails() -> None:
    gate = _gate()
    changes = [("A", "conductor/orphan.py"), ("A", "tests/python/test_orphan.py")]
    sources = {"conductor/orphan.py": "X = 1\n", "tests/python/test_orphan.py": "import conductor.orphan\n"}
    assert gate.verdict(changes, sources, runners="", cap=4) == ["conductor/orphan.py: new module has no named caller"]


def test_at4_a_workflow_command_line_or_dotted_import_counts_as_a_caller() -> None:
    gate = _gate()
    changes = [("A", "reviewer/new_gate.py"), ("A", "conductor/engine/tool.py"), ("A", "reviewer/inner.py")]
    sources = {
        "reviewer/new_gate.py": "from reviewer import inner\n",
        "conductor/engine/tool.py": "X = 1\n",
        "reviewer/inner.py": "Y = 2\n",
    }
    runners = 'run: python reviewer/new_gate.py\ntool = "conductor.engine.tool:main"\n'
    assert gate.verdict(changes, sources, runners=runners, cap=4) == [
        "conductor/engine/tool.py: new module has no named caller"
    ]
