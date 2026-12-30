"""Acceptance tests for the red-first trust gate in the gates package.

Always on at every phase.

A pull request that adds a test must carry a test-only commit whose new tests fail with
``AssertionError`` on CI, and the test file must not change after that commit. A new product
module needs a new test. ``test_char_*`` characterization tests may only land in a tests-only PR.
Pure-function seam; no process, network, git or secret read.
"""

from __future__ import annotations

import importlib
import importlib.util
from typing import Any

MODULE = "reviewer.red_first"

RED_XML = """<testsuites><testsuite tests="2" failures="1" errors="0">
<testcase classname="t" name="test_a"><failure message="assert 1 == 2">E   assert 1 == 2</failure></testcase>
<testcase classname="t" name="test_b"/>
</testsuite></testsuites>"""
MSG_XML = """<testsuites><testsuite tests="1" failures="1" errors="0">
<testcase classname="t" name="test_a"><failure message="AssertionError: conductor.x must exist">x</failure></testcase>
</testsuite></testsuites>"""
WRONG_XML = """<testsuites><testsuite tests="1" failures="1" errors="0">
<testcase classname="t" name="test_a"><failure message="AttributeError: no attribute 'go'">x</failure></testcase>
</testsuite></testsuites>"""
ERROR_XML = """<testsuites><testsuite tests="1" failures="0" errors="1">
<testcase classname="t" name="test_a"><error message="collection failure">x</error></testcase>
</testsuite></testsuites>"""
GREEN_XML = """<testsuites><testsuite tests="1" failures="0" errors="0">
<testcase classname="t" name="test_a"/>
</testsuite></testsuites>"""


def _module(name: str) -> Any:
    if importlib.util.find_spec(name) is None:
        return None
    return importlib.import_module(name)


def _gate() -> Any:
    assert importlib.util.find_spec(MODULE) is not None, "reviewer.red_first must exist"
    return _module(MODULE)


def _commit(gate: Any, sha: str, *changes: tuple[str, str]) -> Any:
    return gate.Commit(sha=sha, changes=tuple(changes))


def test_at1_junit_verdict_names_red_green_and_wrong_red() -> None:
    gate = _gate()
    assert gate.junit_verdict(RED_XML) == "red"
    assert gate.junit_verdict(MSG_XML) == "red"
    assert gate.junit_verdict(GREEN_XML) == "green"
    assert gate.junit_verdict(WRONG_XML) == "wrong"
    assert gate.junit_verdict(ERROR_XML) == "wrong"
    assert gate.junit_verdict("not xml") == "wrong"


def test_at2_a_new_module_without_a_new_test_fails() -> None:
    gate = _gate()
    commits = [_commit(gate, "c1", ("A", "conductor/widget.py"))]
    problems = gate.check(commits, runs={}, edited_after_red=set())
    assert len(problems) == 1 and "conductor/widget.py" in problems[0] and "no new test" in problems[0], problems


def test_at3_the_first_commit_of_a_new_test_must_be_test_only() -> None:
    gate = _gate()
    commits = [_commit(gate, "c1", ("A", "tests/python/test_widget.py"), ("A", "conductor/widget.py"))]
    problems = gate.check(commits, runs={"c1": "red"}, edited_after_red=set())
    assert any("c1" in item and "test-only" in item for item in problems), problems


def test_at4_the_red_commit_must_fail_with_assertion_error_on_ci() -> None:
    gate = _gate()
    commits = [
        _commit(gate, "c1", ("A", "tests/python/test_widget.py")),
        _commit(gate, "c2", ("A", "conductor/widget.py")),
    ]
    assert gate.check(commits, runs={"c1": "red"}, edited_after_red=set()) == []
    green = gate.check(commits, runs={"c1": "green"}, edited_after_red=set())
    assert len(green) == 1 and "green" in green[0], green
    wrong = gate.check(commits, runs={"c1": "wrong"}, edited_after_red=set())
    assert len(wrong) == 1 and "AssertionError" in wrong[0], wrong
    missing = gate.check(commits, runs={}, edited_after_red=set())
    assert len(missing) == 1 and "not run" in missing[0], missing


def test_at5_a_test_edited_after_its_red_commit_fails() -> None:
    gate = _gate()
    commits = [
        _commit(gate, "c1", ("A", "tests/python/test_widget.py")),
        _commit(gate, "c2", ("A", "conductor/widget.py"), ("M", "tests/python/test_widget.py")),
    ]
    problems = gate.check(commits, runs={"c1": "red"}, edited_after_red={"tests/python/test_widget.py"})
    assert any("edited after" in item for item in problems), problems


def test_at6_characterization_tests_only_land_in_a_tests_only_pr() -> None:
    gate = _gate()
    alone = [_commit(gate, "c1", ("A", "tests/python/test_char_widget.py"))]
    assert gate.check(alone, runs={}, edited_after_red=set()) == []
    mixed = [
        _commit(gate, "c1", ("A", "tests/python/test_char_widget.py")),
        _commit(gate, "c2", ("M", "conductor/widget.py")),
    ]
    problems = gate.check(mixed, runs={}, edited_after_red=set())
    assert len(problems) == 1 and "test_char_widget.py" in problems[0], problems


def test_at7_a_pr_without_new_tests_or_new_modules_passes() -> None:
    gate = _gate()
    commits = [_commit(gate, "c1", ("M", "conductor/widget.py"), ("A", "docs/x.md"))]
    assert gate.check(commits, runs={}, edited_after_red=set()) == []
    assert gate.red_commits(commits) == {}


def test_at8_merge_commits_and_foreign_paths_are_dropped() -> None:
    gate = _gate()
    assert hasattr(gate, "own_commits"), "reviewer.red_first.own_commits must exist"
    commits = [
        gate.Commit(sha="c1", changes=(("A", "tests/python/test_widget.py"),)),
        gate.Commit(
            sha="m1",
            changes=(("A", "conductor/other.py"), ("A", "tests/python/test_other.py")),
            merge=True,
        ),
        gate.Commit(sha="c2", changes=(("A", "conductor/widget.py"), ("M", "docs/gone.md"))),
    ]
    own = gate.own_commits(commits, {"tests/python/test_widget.py", "conductor/widget.py"})
    assert [(item.sha, item.changes) for item in own] == [
        ("c1", (("A", "tests/python/test_widget.py"),)),
        ("c2", (("A", "conductor/widget.py"),)),
    ]
    assert gate.check(own, runs={"c1": "red"}, edited_after_red=set()) == []
