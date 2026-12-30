"""Wiring: the cheat-the-test example runs from one file with its data inline."""

from __future__ import annotations

from pathlib import Path

from examples import cheat_the_test
from reviewer import row_manifest

ROOT = Path(__file__).resolve().parents[2]
FOLDER = ROOT / "examples" / "cheat-the-test"


def test_cheat_the_test_wiring() -> None:
    rel = Path(__file__).resolve().relative_to(ROOT).as_posix()
    assert row_manifest.is_wiring_file(rel, stem="cheat_the_test")
    cheat, honest = cheat_the_test.check()
    assert cheat.refused is True
    assert honest.accepted is True


def test_the_example_data_lives_inline_in_one_file() -> None:
    assert sorted(path.name for path in FOLDER.iterdir()) == ["README.md"]
