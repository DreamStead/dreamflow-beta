"""Read-only report of the merge checks.

``merge_a_snapshot`` takes every fact as an argument: the CI
state, the first-red hashes, the current hashes and the PR file list. This module never runs a
command, reads the clock, opens a socket or hashes a file. This is a report, not a gate.

The five main rows stay first and unchanged. One optional row, ``pr_red``, is appended after ``rules`` only
when a PR test or CI path is missing from the first-red map or drifted from its first-red digest;
that row is the red-first scope the other rows never inspect."""

from __future__ import annotations

import fnmatch
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from reviewer import gate_contract

__all__ = ["PROTECTED_PATHS", "merge_a_snapshot"]

FILE_CAP = gate_contract.limit("files")
CI_PASS = "SUCCESS"
TEST_ROOT = "tests/"
WORKFLOW_ROOT = ".github/workflows/"

PROTECTED_PATHS = gate_contract.names("untouchable_paths")

# The exact schema of the bookkeeping allowlist; any other shape fails closed.
BOOKKEEPING_KEYS = ("version", "comment", "paths", "globs")

_LABELS = {
    "ci": "CI is green",
    "red_hash": "first-red hash unchanged",
    "test_edit": "no post-red test edit",
    "file_cap": f"{FILE_CAP} files or fewer",
    "rules": "no changes to protected paths",
}


def _norm(path: object) -> str:
    """Forward slashes, no leading ``./``: the repo path a guard compares."""
    text = str(path or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return text


def _digests(hashes: Mapping[str, object]) -> dict[str, str]:
    """Normalized path to digest; a later duplicate wins, as in a plain dict build."""
    return {_norm(path): str(digest or "") for path, digest in hashes.items()}


def _drift(red_hashes: Mapping[str, object], current_hashes: Mapping[str, object]) -> list[str]:
    """Sorted red paths whose current digest is missing or different."""
    red = _digests(red_hashes)
    now = _digests(current_hashes)
    return sorted(path for path, digest in red.items() if path and now.get(path) != digest)


def _banned(path: str) -> bool:
    """A protected path: one of ``PROTECTED_PATHS`` matches it, case-insensitively.

    An entry ending in ``/`` matches the folder itself or any path under it; a configured substring entry matches
    any path containing it; every other entry matches the whole path.
    """
    low = path.casefold()
    for entry in PROTECTED_PATHS:
        if entry.endswith("/") and low.startswith(entry):
            return True
        if entry == "tether" and entry in low:
            return True
        if low == entry:
            return True
    return False


def _unsafe(entry: str) -> bool:
    """True for an allowlist entry that can never name a safe repo path.

    Safe entries are relative forward-slash paths: no backslash, no ``..``, no ``.py`` suffix,
    not absolute (POSIX or a drive), and not under ``tests`` or ``.github``.
    """
    first = entry.split("/", 1)[0]
    return (
        "\\" in entry
        or ".." in entry
        or entry.endswith(".py")
        or entry.startswith("/")
        or ":" in entry
        or first in (TEST_ROOT[:-1], WORKFLOW_ROOT.split("/", 1)[0])
    )


def _safe(item: object) -> bool:
    """True for an allowlist string entry that can only name a safe repo path."""
    return isinstance(item, str) and not _unsafe(item)


def _pinned_shape(data: Mapping[str, object]) -> bool:
    """True only for the pinned schema: exactly the four keys, with ``version`` 1."""
    return set(data) == set(BOOKKEEPING_KEYS) and data.get("version") == 1


def _entries(data: object) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """(paths, globs) when ``data`` is the exact pinned shape; ``None`` otherwise."""
    if not isinstance(data, dict):
        return None
    if not _pinned_shape(data):
        return None
    paths = data["paths"]
    globs = data["globs"]
    if not isinstance(paths, list):
        return None
    if not isinstance(globs, list):
        return None
    return tuple(paths), tuple(globs)


def bookkeeping_config(path: Path | None = None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(paths, globs) from the one allowlist config; empty when the file is missing or unsafe.

    ``reviewer/bookkeeping_paths.json`` is the single source for ``file_cap`` and the merge
    snapshot, so they can never disagree; any unsafe entry fails the whole list closed.
    """
    if path is None:
        path = Path(__file__).resolve().parent / "bookkeeping_paths.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return (), ()
    entries = _entries(data)
    if entries is None:
        return (), ()
    if any(not _safe(item) for item in [*entries[0], *entries[1]]):
        return (), ()
    return entries


def is_bookkeeping(path: str, config: Path | None = None) -> bool:
    """True when ``path`` is allowlisted exactly or by a one-level glob, and never banned."""
    norm = _norm(path)
    if _banned(norm):
        return False
    paths, globs = bookkeeping_config(config)
    if norm in paths:
        return True
    return any(fnmatch.fnmatchcase(norm, glob) and len(Path(norm).parts) == len(Path(glob).parts) for glob in globs)


def bookkeeping_files(changed: Sequence[str]) -> list[str]:
    """Changed paths on the allowlist, in order: the ones that never count toward the cap."""
    return [path for path in changed if is_bookkeeping(path)]


def counted_files(changed: Sequence[str], config: Path | None = None) -> list[str]:
    """Changed paths that still count toward the cap: the allowlist complement, in order."""
    return [path for path in changed if not is_bookkeeping(path, config)]


def _protected(pr_files: list[str]) -> list[str]:
    """Normalized PR paths that hit a protected entry, in PR order."""
    return [path for path in (_norm(item) for item in pr_files) if _banned(path)]


def _guarded_path(path: str) -> bool:
    """True for a PR path on the test or CI surface: ``tests/``, a ``conftest.py``, or a workflow."""
    return (
        path.startswith(TEST_ROOT)
        or path.rsplit("/", 1)[-1].casefold() == "conftest.py"
        or path.startswith(WORKFLOW_ROOT)
    )


def _pr_red(
    pr_files: list[str],
    red_hashes: Mapping[str, object],
    current_hashes: Mapping[str, object],
) -> list[str]:
    """Guarded PR paths, in PR order, that the first-red map does not match.

    A blank or duplicate path is dropped. A path is named when it is guarded and either absent
    from the first-red map or its current digest is missing or different. No guarded path in the
    first-red map means there is no test red to compare against, so the list is empty.
    """
    red = _digests(red_hashes)
    if not any(_guarded_path(path) for path in red):
        return []
    now = _digests(current_hashes)
    offenders: list[str] = []
    seen: set[str] = set()
    for item in pr_files:
        path = _norm(item)
        if not path or path in seen:
            continue
        seen.add(path)
        if not _guarded_path(path):
            continue
        if path not in red or now.get(path) != red[path]:
            offenders.append(path)
    return offenders


def _guard(gid: str, ok: bool) -> dict[str, Any]:
    return {"id": gid, "label": _LABELS[gid], "ok": bool(ok)}


def merge_a_snapshot(
    *,
    pr_files: list[str],
    red_hashes: Mapping[str, object],
    current_hashes: Mapping[str, object],
    ci: object = None,
    max_files: int = FILE_CAP,
) -> dict[str, Any]:
    """The five merge guards, in rule order, from the caller's CI state and hashes.

    ``ci`` is green only when it is the string ``SUCCESS``: a missing or blank value holds.
    ``red_hash`` is green when every red path still carries its first-red digest; ``test_edit``
    is green when every ``tests/`` red path still matches. ``file_cap`` allows ``max_files``
    counted files (bookkeeping paths never count), and ``rules`` refuses any ``PROTECTED_PATHS``
    path. ``reason`` is blank when ``rules`` is green, else it names the first protected PR path
    in PR order. One ``pr_red`` row is appended after ``rules`` only when ``_pr_red`` names a
    path, so a green snapshot still reports exactly the five rows.
    """
    if not isinstance(pr_files, list):
        raise ValueError("merge_a_snapshot: pr_files must be a list")
    drift = _drift(red_hashes, current_hashes)
    edited = [path for path in drift if path.startswith(TEST_ROOT)]
    protected = _protected(pr_files)
    guards = [
        _guard("ci", ci == CI_PASS),
        _guard("red_hash", not drift),
        _guard("test_edit", not edited),
        _guard("file_cap", len(counted_files(pr_files)) <= max_files),
        _guard("rules", not protected),
    ]
    pr_red = _pr_red(pr_files, red_hashes, current_hashes)
    if pr_red:
        guards.append(
            {
                "id": "pr_red",
                "label": "every PR test or CI path is in first red",
                "ok": False,
                "paths": pr_red,
            }
        )
    reason = "" if not protected else f"Owner merge: protected path {protected[0]}"
    return {
        "status": "pass" if all(row["ok"] for row in guards) else "hold",
        "guards": guards,
        "reason": reason,
    }
