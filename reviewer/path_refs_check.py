"""Path-reference, rule-source and absolute-path checks for a project's agent instructions.

The module is project-agnostic: the agent file and rule-source list come from the
target project's ``pyproject.toml`` (``[tool.row_block].agents_path`` and
``[tool.designer_prepack].rule_paths``). A project without those keys opts out; a
project with a broken table fails closed.

``repo_path_problems`` scans backticked repository paths in the agent file at a git
revision and reports each path that is not tracked there. ``rule_source_problems``
requires an explicit ``<agent>: unaffected — <reason>`` line in a PR body when a
rule source changes without the agent file. ``pc_path_problems`` checks backticked
absolute Windows paths on the PC. Read-only: no writes and no network.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from subprocess import SubprocessError
from typing import Any, cast

from reviewer import file_cap

__all__ = [
    "Binding",
    "apply_path_refs",
    "finish_path_refs",
    "inline_code",
    "load_binding",
    "pc_path_problems",
    "repo_path_problems",
    "rule_source_problems",
]

CONFIG_NAME = "pyproject.toml"
TOOL_KEY = "tool"
ROW_BLOCK_KEY = "row_block"
AGENTS_KEY = "agents_path"
PREPACK_KEY = "designer_prepack"
RULES_KEY = "rule_paths"
INLINE_CODE = re.compile(r"`([^`\n]+)`")
UNAFFECTED = "unaffected"
DASH = " — "
GIT_TIMEOUT_S = 60
SLASH = PurePosixPath("a", "b").as_posix()[1]
BACKSLASH = str(PureWindowsPath("a", "b"))[1]
DOT_SLASH = "." + SLASH


@dataclass(frozen=True)
class Binding:
    """The profile-driven agent file and rule-source paths for one project."""

    agents_path: str
    rule_paths: tuple[str, ...]


def _normalize(value: object) -> str:
    text = str(value or "").replace(BACKSLASH, SLASH).strip()
    while text.startswith(DOT_SLASH):
        text = text[len(DOT_SLASH) :]
    return text


def _valid_strings(value: object) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(item, str) and item.strip() for item in cast(list[object], value))
    )


def _strings(value: object, message: str) -> tuple[str, ...]:
    if not _valid_strings(value):
        raise ValueError(message)
    return tuple(_normalize(item) for item in cast(list[object], value))


def _tool_pair(tool: Mapping[str, Any]) -> tuple[Mapping[str, Any], Mapping[str, Any]] | None:
    row = tool.get(ROW_BLOCK_KEY)
    prepack = tool.get(PREPACK_KEY)
    if not isinstance(row, Mapping) or not isinstance(prepack, Mapping):
        return None
    return row, prepack


def _binding(tool: Mapping[str, Any]) -> Binding | None:
    pair = _tool_pair(tool)
    if pair is None:
        return None
    row, prepack = pair
    raw_rules = prepack.get(RULES_KEY)
    agents = _normalize(row.get(AGENTS_KEY))
    if not agents and raw_rules is None:
        return None
    if not agents:
        raise ValueError(f"path-ref config needs {ROW_BLOCK_KEY}.{AGENTS_KEY}")
    return Binding(agents, _strings(raw_rules, f"path-ref config needs {PREPACK_KEY}.{RULES_KEY} strings"))


def load_binding(root: str | Path) -> Binding | None:
    """Read the target project's agent and rule-source paths; ``None`` when the project opts out."""
    target = Path(root) / CONFIG_NAME
    if not target.is_file():
        return None
    try:
        document = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"cannot read path-ref config {target}: {exc}") from exc
    tool = document.get(TOOL_KEY)
    if not isinstance(tool, Mapping):
        return None
    return _binding(tool)


def inline_code(line: str) -> list[str]:
    """Every inline backtick code span on one line, in order."""
    return [match.group(1) for match in INLINE_CODE.finditer(line)]


def _git_text(repo: Path, args: list[str]) -> str:
    try:
        return file_cap._git(repo, GIT_TIMEOUT_S, *args)  # pyright: ignore[reportPrivateUsage]
    except (OSError, UnicodeError, SubprocessError, SystemExit) as exc:
        raise ValueError(f"git {' '.join(args)} failed: {exc}") from exc


def _head_files(repo: Path, head: str) -> list[str]:
    text = _git_text(repo, ["ls-tree", "-r", "--name-only", "-z", head])
    return [item for item in text.split(chr(0)) if item]


def _absolute_path(text: str) -> bool:
    return text.startswith(SLASH) or bool(PureWindowsPath(text).drive)


def _usable_repo_text(raw: str) -> str:
    text = _normalize(raw)
    if not text or any(char.isspace() for char in text) or _absolute_path(text):
        return ""
    return text


def _candidate(raw: str, top_dirs: set[str]) -> str:
    text = _usable_repo_text(raw)
    if not text:
        return ""
    parts = PurePosixPath(text).parts
    return text if parts and parts[0] in top_dirs else ""


def _exists(path: str, files: list[str]) -> bool:
    base = path[:-1] if path.endswith(SLASH) else path
    return path in files or any(item == base or item.startswith(base + SLASH) for item in files)


def _top_dirs(files: list[str]) -> set[str]:
    found: set[str] = set()
    for item in files:
        parts = PurePosixPath(item).parts
        if len(parts) > 1:
            found.add(parts[0])
    return found


def _line_missing(line: str, top_dirs: set[str], files: list[str]) -> list[str]:
    found: list[str] = []
    for raw in inline_code(line):
        path = _candidate(raw, top_dirs)
        if path and not _exists(path, files):
            found.append(path)
    return found


def _line_problems(text: str, agents_path: str, files: list[str]) -> list[str]:
    top_dirs = _top_dirs(files)
    found: list[str] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        found.extend(f"{agents_path}:{line_no}: {path} does not exist" for path in _line_missing(line, top_dirs, files))
    return found


def repo_path_problems(root: str | Path, head: str = "HEAD", *, binding: Binding | None = None) -> list[str]:
    """Missing backticked repo paths in the agent file at ``head``; fail closed on git errors."""
    base = Path(root)
    found_binding = binding or load_binding(base)
    if found_binding is None:
        return []
    agents = found_binding.agents_path
    try:
        files = _head_files(base, head)
        if agents not in files:
            return []
        text = _git_text(base, ["show", f"{head}:{agents}"])
    except ValueError as exc:
        return [f"{agents}: path-ref check failed: {exc}"]
    return _line_problems(text, agents, files)


def _unaffected_prefix(agents_path: str) -> str:
    return f"{agents_path}: {UNAFFECTED}{DASH}"


def _has_unaffected(body: str, agents_path: str) -> bool:
    prefix = _unaffected_prefix(agents_path)
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith(prefix) and stripped[len(prefix) :].strip():
            return True
    return False


def _normalized_paths(changed: Iterable[object]) -> set[str]:
    paths: set[str] = set()
    for item in changed:
        path = _normalize(item)
        if path:
            paths.add(path)
    return paths


def _rule_problem(path: str, agents_path: str, prefix: str) -> str:
    return f"{path}: rule source changed; update {agents_path} or add {prefix}<reason> to the PR body"


def _rule_sources(paths: set[str], binding: Binding) -> list[str]:
    configured = set(binding.rule_paths)
    return [path for path in sorted(paths) if path in configured and path != binding.agents_path]


def rule_source_problems(changed: Iterable[object], pr_body: str, *, binding: Binding) -> list[str]:
    """Problems when a rule source changed without the agent file or a recorded unaffected line."""
    paths = _normalized_paths(changed)
    if binding.agents_path in paths:
        return []
    sources = _rule_sources(paths, binding)
    if not sources or _has_unaffected(pr_body, binding.agents_path):
        return []
    prefix = _unaffected_prefix(binding.agents_path)
    return [_rule_problem(path, binding.agents_path, prefix) for path in sources]


def rule_source_gate(root: str | Path, changed: Iterable[object], pr_body: str) -> list[str]:
    """Load the profile and run the rule-source check; a broken profile fails closed."""
    try:
        binding = load_binding(root)
        if binding is None:
            return []
        return rule_source_problems(changed, pr_body, binding=binding)
    except (OSError, ValueError) as exc:
        return [f"path-refs: {exc}"]


def _pc_candidate(raw: str) -> str:
    text = raw.strip()
    if not text or any(char.isspace() for char in text):
        return ""
    return text if PureWindowsPath(text).drive else ""


def _pc_missing_line(line: str, check: Callable[[str], bool]) -> list[str]:
    missing: list[str] = []
    for raw in inline_code(line):
        path = _pc_candidate(raw)
        if path and not check(path):
            missing.append(path)
    return missing


def _pc_problems(text: str, agents: str, check: Callable[[str], bool]) -> list[str]:
    found: list[str] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        found.extend(f"{agents}:{line_no}: {path} does not exist" for path in _pc_missing_line(line, check))
    return found


def _agent_source(root: Path, binding: Binding | None) -> tuple[str, Path] | None:
    found = binding or load_binding(root)
    if found is None:
        return None
    return found.agents_path, root / found.agents_path


def pc_path_problems(
    root: str | Path,
    *,
    binding: Binding | None = None,
    exists: Callable[[str], bool] | None = None,
) -> list[str]:
    """Missing backticked absolute Windows paths in the agent file on the PC."""
    base = Path(root)
    found = _agent_source(base, binding)
    if found is None:
        return []
    agents, source = found
    if not source.is_file():
        return []
    try:
        text = source.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return [f"{agents}: path-ref check failed: {exc}"]
    check = exists or (lambda item: Path(item).exists())
    return _pc_problems(text, agents, check)


def _path_refs_result(worktree: str | Path, is_pc: Callable[[], bool]) -> dict[str, Any]:
    if not is_pc():
        return {"ok": True, "problems": []}
    try:
        problems = pc_path_problems(worktree)
    except (OSError, ValueError) as exc:
        problems = [f"path-refs: {exc}"]
    return {"ok": not problems, "problems": problems}


def apply_path_refs(
    run: dict[str, Any], worktree: str | Path, is_pc: Callable[[], bool]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Attach the PC path-ref result to a local CI replay and fail a bad run."""
    result = _path_refs_result(worktree, is_pc)
    if not result["ok"]:
        run["passed"] = False
    return run, result


def finish_path_refs(payload: dict[str, Any], worktree: str | Path, is_pc: Callable[[], bool]) -> bool:
    """Attach the PC path-ref result to a local CI main payload and return its verdict."""
    result = _path_refs_result(worktree, is_pc)
    payload["path_refs"] = result
    if result["ok"]:
        return True
    payload["passed"] = False
    payload.setdefault("reason", "path_refs")
    return False
