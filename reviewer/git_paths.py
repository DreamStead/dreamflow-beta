# pyright: strict
"""Shared readers for git paths without C-style quoting.

Git C-quotes paths that contain non-ASCII characters unless ``-z`` is used. Every git path reader
here asks for NUL-separated UTF-8 output and decodes it once; ``unquote`` is the fallback for a
path that already arrived C-quoted.
"""

from __future__ import annotations

import codecs
import importlib
import shutil
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, cast

__all__ = ["diff_name_status", "diff_name_status_text", "ls_tree_names", "nul_paths", "parse_name_status", "unquote"]

_NUL = "\0"


def _decode(raw: bytes | str) -> str:
    return raw.decode("utf-8", errors="surrogateescape") if isinstance(raw, bytes) else raw


def nul_paths(raw: bytes | str) -> list[str]:
    """Paths from ``git ... -z`` output; empty records are dropped."""
    return [part for part in _decode(raw).split(_NUL) if part]


def _nul_rows(parts: list[str]) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    tokens = iter(parts)
    for status in tokens:
        old = next(tokens, "")
        new = next(tokens, old) if status[:1] in {"R", "C"} else old
        rows.append((status, old, new))
    return rows


def _text_rows(raw: str) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    for line in raw.splitlines():
        fields = line.split("\t")
        if len(fields) >= 2:
            rows.append((fields[0], fields[1], fields[-1]))
    return rows


def parse_name_status(raw: bytes | str) -> list[tuple[str, str, str]]:
    """``(status, old, new)`` rows from ``git diff -z --name-status`` output.

    Legacy newline/tab rows from injected test runners are also accepted. A non-rename row has
    ``new == old``, matching ``git diff --name-status`` on one path.
    """
    text = _decode(raw)
    if not text:
        return []
    if _NUL in text:
        return _nul_rows([part for part in text.split(_NUL) if part])
    return _text_rows(text)


def _file_cap_run_hidden(argv: Sequence[str], **kwargs: Any) -> Any:
    """Builder-less fixture fallback: delegate to ``reviewer.file_cap._proc``."""
    from reviewer import file_cap

    _, _, repo, *args = argv
    timeout_s = int(kwargs.get("timeout", 60))
    return file_cap._proc(Path(repo), timeout_s, args)  # pyright: ignore[reportPrivateUsage]


def _resolve_run_hidden() -> Callable[..., Any]:
    """The optional external process helper when available, else the local fallback."""
    try:
        helper = importlib.import_module("builder.spawn").run_hidden
    except (ImportError, AttributeError):
        return _file_cap_run_hidden
    return cast("Callable[..., Any]", helper)


run_hidden: Callable[..., Any] = _resolve_run_hidden()


def _git(repo: Path, timeout_s: int, args: Sequence[str], missing: str) -> bytes:
    git = shutil.which("git")
    if git is None:
        raise SystemExit(missing)
    argv = [git, "-C", str(repo), *args]
    done = run_hidden(argv, capture_output=True, check=True, timeout=timeout_s)
    return done.stdout


def diff_name_status_text(
    repo: Path, timeout_s: int, *revs: str, renames: bool = True, missing: str = "git not found"
) -> str:
    """Raw ``git diff -z --name-status`` text, decoded as UTF-8."""
    flags = ["diff", "-z", "--name-status", "--find-renames" if renames else "--no-renames", *revs]
    return _decode(_git(repo, timeout_s, flags, missing))


def diff_name_status(
    repo: Path, timeout_s: int, *revs: str, renames: bool = True, missing: str = "git not found"
) -> list[tuple[str, str, str]]:
    """``git diff -z --name-status`` rows, unquoted and decoded as UTF-8."""
    return parse_name_status(diff_name_status_text(repo, timeout_s, *revs, renames=renames, missing=missing))


def ls_tree_names(repo: Path, timeout_s: int, rev: str, *, missing: str = "git not found") -> list[str]:
    """``git ls-tree -r -z --name-only`` paths for ``rev``."""
    data = _git(repo, timeout_s, ["ls-tree", "-r", "-z", "--name-only", rev], missing)
    return nul_paths(data)


def unquote(path: str) -> str:
    """Decode one git C-quoted path; a plain path is returned unchanged."""
    if len(path) < 2 or path[:1] != '"' or path[-1:] != '"':
        return path
    try:
        data, _ = codecs.escape_decode(path[1:-1].encode("utf-8"))
    except ValueError:
        return path
    return data.decode("utf-8", errors="surrogateescape")
