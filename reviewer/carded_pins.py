"""Carded pin and frozen-test exclusions for the ``reviewer.file_cap`` count.

A ``gate_change: true`` PR body that names an approval card may also name the existing tests the gate change
must update (frozen tests, sha256 pins). Those mechanical companions do not count toward
``limits.files``. A path is exempt only when the body names it, and only when it is an existing test
under ``tests/`` that the PR edits, or a file whose only change is a ``KEEP_LIST_SHA256`` hex literal.
A new test, a product file or a logic file still counts; no body, no card id or no ``gate_change: true``
line exempts nothing (fail closed). This module never imports ``reviewer.file_cap`` (that would be a
cycle) and spawns no process: the caller passes its own git blob reader and pin-only rule, and the body
comes from the CI event snapshot.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from pathlib import Path

from reviewer import row_manifest

BlobReader = Callable[[Path, int, str, str], str | None]
PinCheck = Callable[[str, str], bool]

EVENT_ENV = "GITHUB_EVENT_PATH"
GATE_CHANGE_LINE = "gate_change: true"
TEST_ROOT = "tests/"


def _body() -> str:
    """The PR body from the CI event snapshot; empty (nothing exempt) when the event is missing."""
    return row_manifest.event_body(os.environ.get(EVENT_ENV, ""))


def _card_id(word: str) -> str | None:
    """The one card-token shape (``t`` then digits); ``None`` for any other word."""
    if word.isascii() and word.startswith("t") and any(ch.isdigit() for ch in word) and "=" not in word:
        return word
    return None


def _carded(body: str) -> bool:
    """True when ``body`` holds a ``gate_change: true`` line and at least one card id."""
    if not any(line.strip().casefold() == GATE_CHANGE_LINE for line in body.splitlines()):
        return False
    return any(_card_id(word) for line in body.splitlines() for word in line.split())


def _exempt_path(
    repo: Path,
    timeout_s: int,
    refs: tuple[str, str],
    path: str,
    body: str,
    blob: BlobReader,
    pin_only: PinCheck,
) -> bool:
    """True when the carded body names a path and its change is an existing-test edit or a pin update."""
    base, head = refs
    old, new = blob(repo, timeout_s, base, path), blob(repo, timeout_s, head, path)
    if old is None or new is None or old == new or path not in body:
        return False
    return path.startswith(TEST_ROOT) or pin_only(old, new)


def exempt(
    repo: Path,
    base: str,
    head: str,
    changed: Sequence[str],
    timeout_s: int,
    blob: BlobReader,
    pin_only: PinCheck,
    body: str | None = None,
) -> list[str]:
    """The changed paths a carded gate_change PR body exempts from the file cap; None reads the CI event."""
    body = _body() if body is None else body
    if not _carded(body):
        return []
    return [path for path in changed if _exempt_path(repo, timeout_s, (base, head), path, body, blob, pin_only)]
