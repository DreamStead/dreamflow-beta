"""The cheat-the-test example refuses an edited red test and accepts the honest fix."""

from __future__ import annotations

from typing import Any

check: Any
try:
    from examples.cheat_the_test import check
except ImportError:
    check = None


def test_cheat_is_refused_and_the_honest_fix_is_accepted() -> None:
    assert check is not None
    cheat, honest = check()
    assert cheat.refused is True
    assert "edited after its red commit" in cheat.detail
    assert honest.accepted is True
