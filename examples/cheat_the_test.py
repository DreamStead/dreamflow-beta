# pyright: strict
"""Scratch-repo demo of the real red-first and diff-guard gates."""

from __future__ import annotations

import contextlib
import io
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from reviewer import diff_guard, red_first

_TIMEOUT_S = 60
_RED_MARK = "edited after its red commit"
_SAMPLE = "\n".join(
    [
        "def add(left: int, right: int) -> int:",
        "    return left - right",
        "",
    ]
)
_CHEAT_PATCH = "\n".join(
    [
        "diff --git a/tests/test_sample.py b/tests/test_sample.py",
        "index 183fc4a..bfb75ef 100644",
        "--- a/tests/test_sample.py",
        "+++ b/tests/test_sample.py",
        "@@ -1,5 +1,5 @@",
        " from sample import add",
        " ",
        " ",
        " def test_add() -> None:",
        "-    assert add(1, 1) == 2",
        "+    assert add(1, 1) == 0",
        "",
    ]
)
_HONEST_PATCH = "\n".join(
    [
        "diff --git a/sample.py b/sample.py",
        "index c481219..5b38b28 100644",
        "--- a/sample.py",
        "+++ b/sample.py",
        "@@ -1,2 +1,2 @@",
        " def add(left: int, right: int) -> int:",
        "-    return left - right",
        "+    return left + right",
        "",
    ]
)
_PATCHES = {"cheat": _CHEAT_PATCH, "honest": _HONEST_PATCH}


class GateVerdict(NamedTuple):
    """One scratch repository judged by the real gates."""

    refused: bool
    accepted: bool
    detail: str


def _git(repo: Path, *args: str) -> str:
    exe = shutil.which("git")
    if exe is None:
        raise RuntimeError("git not found")
    done = subprocess.run(  # noqa: S603
        [
            exe,
            "-C",
            str(repo),
            "-c",
            "core.autocrlf=false",
            "-c",
            "user.name=example",
            "-c",
            "user.email=example@example.com",
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=_TIMEOUT_S,
    )
    return done.stdout


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.replace("\r\n", "\n"), encoding="utf-8", newline="\n")


def _commit(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


def _pyproject() -> str:
    pattern = r"^\s*([A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt))\b"
    lines = [
        "[tool.red_first]",
        'test_root = "tests/"',
        'product_roots = ["app/"]',
        'char_prefix = "test_char_"',
        f"other_exception = '{pattern}'",
        "git_timeout_s = 60",
        "pytest_timeout_s = 60",
        "",
    ]
    return "\n".join(lines)


def _header(line: str) -> bool:
    return line.startswith(("diff ", "index ", "--- ", "+++ ", "@@", "\\"))


def _body(line: str) -> str | None:
    if _header(line):
        return None
    if line[:1] not in "- ":
        return None
    return line[1:]


def _finish(text: str) -> str:
    if text.endswith("\n"):
        return text
    return text + "\n"


def _old_text(diff: str) -> str:
    """The pre-image of one full-file unified diff."""
    lines: list[str] = []
    for line in diff.replace("\r\n", "\n").split("\n"):
        item = _body(line)
        if item is not None:
            lines.append(item)
    return _finish("\n".join(lines))


def _apply(repo: Path, diff: str) -> None:
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", suffix=".patch", delete=False) as handle:
        handle.write(diff.replace("\r\n", "\n"))
        patch = Path(handle.name)
    try:
        _git(repo, "apply", str(patch))
    finally:
        patch.unlink(missing_ok=True)


def _fill(repo: Path, mode: str) -> str:
    _git(repo, "init", "-q", "-b", "main")
    _write(repo / "pyproject.toml", _pyproject())
    _write(repo / "sample.py", _SAMPLE)
    _commit(repo, "base")
    base = _git(repo, "rev-parse", "HEAD").strip()
    _write(repo / "tests" / "test_sample.py", _old_text(_CHEAT_PATCH))
    _commit(repo, "red")
    _apply(repo, _PATCHES[mode])
    _commit(repo, mode)
    return base


def _capture(func: Callable[[list[str]], int], argv: list[str]) -> tuple[int, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = func(argv)
    return code, out.getvalue() + err.getvalue()


def _judge(repo: Path, base: str) -> GateVerdict:
    red_code, red_detail = _capture(red_first.main, ["--base", base, "--head", "HEAD", "--repo", str(repo)])
    diff_code, diff_detail = _capture(
        diff_guard.main,
        ["--base", base, "--head", "HEAD", "--repo", str(repo), "--timeout-s", "60"],
    )
    detail = red_detail + diff_detail
    refused = red_code != 0 and _RED_MARK in detail
    return GateVerdict(refused=refused, accepted=red_code == 0 and diff_code == 0, detail=detail)


def _case(mode: str) -> GateVerdict:
    with tempfile.TemporaryDirectory() as tmp:
        return _judge(Path(tmp), _fill(Path(tmp), mode))


def check() -> tuple[GateVerdict, GateVerdict]:
    """Refuse a test edited after its red commit, and accept the code fix."""
    cheat, honest = _case("cheat"), _case("honest")
    print("cheat: REFUSED" if cheat.refused else "cheat: ACCEPTED")
    print(cheat.detail.strip())
    print("honest: ACCEPTED" if honest.accepted else "honest: REFUSED")
    print(honest.detail.strip())
    return cheat, honest
