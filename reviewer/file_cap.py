# pyright: strict
"""File cap + named caller trust gate; dead-module bookkeeping uncounted."""

from __future__ import annotations

import argparse
import ast
import io
import os
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Collection, Mapping, Sequence
from functools import lru_cache
from pathlib import Path, PurePosixPath
from posixpath import sep as SLASH
from typing import Any, NamedTuple, cast

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from reviewer import carded_pins, git_paths, merge_guards, row_manifest  # noqa: E402
from reviewer import permission_policy as permission_policy  # noqa: E402

__all__ = [
    "_blob",
    "_pin_only",
    "_runner_files_text",
    "bookkeeping_paths",
    "cap_line",
    "cap_ok",
    "counted",
    "event_waiver",
    "gate_approved",
    "keep_paths",
    "live_modules",
    "local_waiver",
    "lost_callers",
    "main",
    "spec_waiver",
    "tier",
    "verdict",
    "waiver_max",
]
PYPROJECT = ROOT / "pyproject.toml"
GUARD_CONF = ("tool", "gates", "diff_guard")
TESTS = "tests"
SUFFIX = ".py"
PACKAGE_INIT = "__init__.py"
ROOTS: tuple[str, ...] = tuple(tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["tool"]["file_cap"]["caller_roots"])
RUNNER_FILES = ("pyproject.toml", "/".join((".github", "workflows")), "config.d")
RUNNER_BIN = "python"
_HOOK_DIR = ".githooks"
_MODULE_ROOTS = tuple(root.rstrip(SLASH) for root in ROOTS)
_Sources = Mapping[str, str]
_Changes = Sequence[tuple[str, str]]
_Rows = Sequence[tuple[str, str, str]]
_Roots = Sequence[str]
EVENT_ENV = "GITHUB_EVENT_PATH"
KEEP_LIST = ROOT / "reviewer" / "critical_path_keep.toml"
GREP_FOUND, GREP_NONE = 0, 1
MAIN_FUNC = "main"
MODULE_NAME = "__name__"
MAIN_MODULE = "__main__"


def _is_product(path: str, roots: Sequence[str]) -> bool:
    return path.endswith(SUFFIX) and any(path.startswith(root) for root in roots)


def _module_of(path: str) -> str:
    """The dotted module name of a ``.py`` path."""
    return path.removesuffix(SUFFIX).replace(SLASH, ".")


def _from_names(node: ast.ImportFrom) -> set[str]:
    """The module and each imported name of a ``from ... import`` node; a relative import adds nothing."""
    if node.level or not node.module:
        return set()
    return {node.module} | {f"{node.module}.{alias.name}" for alias in node.names}


def _imports_from(node: ast.AST) -> set[str]:
    """The dotted names one ``import`` or ``from ... import`` node adds; other nodes add nothing."""
    if isinstance(node, ast.Import):
        return {alias.name for alias in node.names}
    if not isinstance(node, ast.ImportFrom):
        return set()
    return _from_names(node)


@lru_cache
def _names_cached(text: str) -> frozenset[str]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return frozenset()
    return frozenset(set[str]().union(*(_imports_from(node) for node in ast.walk(tree))))


def _names(text: str) -> set[str]:
    return set(_names_cached(text))


def _runner_token(token: str, tree: Sequence[str]) -> str | None:
    clean = PurePosixPath(token.strip("\"'")).as_posix()
    if "=" in clean or ":" in clean:
        return None
    path = clean if clean.endswith(SUFFIX) else clean.replace(".", SLASH) + SUFFIX
    return _module_of(path) if path in tree else None


def _invoked(tree: Sequence[str], runners: str) -> set[str]:
    stems: set[str] = row_manifest._hook_stems(runners)  # pyright: ignore[reportPrivateUsage]
    found = set(_named_by_hook(tree, stems))
    for line in runners.splitlines():
        if RUNNER_BIN not in line and " " in line.strip():
            continue
        for token in line.split():
            name = _runner_token(token, tree)
            if name is not None:
                found.add(name)
    return found


def _closure(graph: Mapping[str, set[str]], roots: set[str]) -> set[str]:
    """``roots`` plus every name reachable from them through ``graph``."""
    live = set(roots)
    pending = [name for name in sorted(live) if name in graph]
    while pending:
        for name in graph[pending.pop()] - live:
            live.add(name)
            if name in graph:
                pending.append(name)
    return live


def live_modules(sources: Mapping[str, str], runners: str, *, roots: Sequence[str] = ROOTS) -> set[str]:
    """Dotted names of the runner-invoked product modules and every product module they import, transitively."""
    graph = {_module_of(path): _names(text) for path, text in sources.items() if _is_product(path, roots)}
    return _closure(graph, _invoked(list(sources), runners))


def _is_name(node: ast.AST, name: str) -> bool:
    """True when ``node`` is the ``Name`` ``name``."""
    return isinstance(node, ast.Name) and node.id == name


def _is_constant(node: ast.AST, value: str) -> bool:
    """True when ``node`` is a string constant of ``value``."""
    return isinstance(node, ast.Constant) and node.value == value


def _eq_only(ops: Sequence[ast.cmpop]) -> bool:
    """True when ``ops`` holds exactly one operator and it is ``==``."""
    return len(ops) == 1 and isinstance(ops[0], ast.Eq)


def _name_is_main(compare: ast.Compare) -> bool:
    """True when ``compare`` tests ``__name__`` against ``"__main__"``."""
    return _is_name(compare.left, MODULE_NAME) and _is_constant(compare.comparators[0], MAIN_MODULE)


def _main_test(node: ast.AST) -> bool:
    """True for the canonical ``__name__ == "__main__"`` comparison."""
    return isinstance(node, ast.Compare) and _eq_only(node.ops) and _name_is_main(node)


def _main_def(node: ast.AST) -> bool:
    """True for a top-level ``def main`` or ``async def main``."""
    return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == MAIN_FUNC


def _guard_block(node: ast.AST) -> bool:
    """True for a top-level ``if __name__ == "__main__":`` block."""
    return isinstance(node, ast.If) and _main_test(node.test)


def _main_guard(path: str, text: str, stems: Collection[str]) -> list[str]:
    """One guard line for a ``-m``-named module that defines ``main`` and has no ``__main__`` guard."""
    if path.removesuffix(SUFFIX).rsplit(SLASH, 1)[-1] not in stems:
        return []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    if not any(map(_main_def, tree.body)) or any(map(_guard_block, tree.body)):
        return []
    return [f"{path}: named by python -m but has no __main__ guard"]


def _guard_changed(status: str, path: str, roots: Sequence[str]) -> bool:
    """True for a changed or added product module that is not a package ``__init__``."""
    return status[:1] in ("A", "M") and _is_product(path, roots) and not path.endswith(PACKAGE_INIT)


def _guard_problems(changes: _Changes, sources: _Sources, *, runners: str, roots: _Roots = ROOTS) -> list[str]:
    """The guard line for each changed or added product module a ``-m`` stem names."""
    stems = row_manifest._hook_stems(runners)  # pyright: ignore[reportPrivateUsage]
    return [
        line
        for status, path in changes
        if _guard_changed(status, path, roots)
        for line in _main_guard(path, sources.get(path, ""), stems)
    ]


def _named(path: str, live: Collection[str]) -> bool:
    """True when a live product module imports ``path`` (or a module under it); a dead importer never counts."""
    dotted = _module_of(path)
    return any(name == dotted or name.startswith(dotted + ".") for name in live)


def _untested_add(status: str, path: str, roots: Sequence[str]) -> bool:
    """True for an added product module that is not a package ``__init__``."""
    return status[:1] == "A" and _is_product(path, roots) and not path.endswith(PACKAGE_INIT)


def _added(changes: Sequence[tuple[str, str]], live: Collection[str], roots: Sequence[str]) -> list[str]:
    """One ``no named caller`` line for every added product module the live set does not name."""
    return [
        f"{path}: new module has no named caller"
        for status, path in changes
        if _untested_add(status, path, roots) and not _named(path, live)
    ]


def _lost(path: str, before: Collection[str], after: Collection[str], head: _Sources, roots: _Roots) -> bool:
    """True when ``path`` is live on base, still present on head and uncalled there."""
    return (
        _is_product(path, roots)
        and not path.endswith(PACKAGE_INIT)
        and path in head
        and _named(path, before)
        and not _named(path, after)
    )


def lost_callers(
    base_sources: _Sources, head_sources: _Sources, *, base_runners: str, head_runners: str, roots: _Roots = ROOTS
) -> list[str]:
    """``<path>: lost its last live caller`` for each product module that loses its last live caller."""
    before = live_modules(base_sources, base_runners, roots=roots)
    after = live_modules(head_sources, head_runners, roots=roots)
    return sorted(
        f"{path}: lost its last live caller" for path in base_sources if _lost(path, before, after, head_sources, roots)
    )


def verdict(
    changes: _Changes,
    sources: _Sources,
    *,
    runners: str,
    cap: int,
    roots: _Roots = ROOTS,
    base_sources: _Sources | None = None,
    base_runners: str = "",
) -> list[str]:
    """Problems for ``(status, path)`` changes given head ``sources`` and runner text; empty passes."""
    problems: list[str] = []
    if len(changes) > cap:
        problems.append(f"{len(changes)} files changed, over the cap of {cap}")
    live = live_modules(sources, runners, roots=roots)
    problems.extend(_added(changes, live, roots))
    problems.extend(_guard_problems(changes, sources, runners=runners, roots=roots))
    if base_sources is not None:
        problems.extend(
            lost_callers(base_sources, sources, base_runners=base_runners or runners, head_runners=runners, roots=roots)
        )
    return problems


def _proc(repo: Path, t: int, args: Sequence[str], data: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    git = shutil.which("git") or sys.exit("file-cap: git not found")
    argv = [git, "-C", str(repo), *args]
    return subprocess.run(argv, input=data, capture_output=True, check=True, timeout=t)  # noqa: S603


def _git(repo: Path, timeout_s: int, *args: str) -> str:
    return _proc(repo, timeout_s, args).stdout.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def cat_file_batch(repo: Path, timeout_s: int, ref: str, paths: Sequence[str]) -> dict[str, str]:
    if not paths:
        return {}
    data = "".join(f"{ref}:{p}\n" for p in paths).encode("utf-8")
    buf = io.BytesIO(_proc(repo, timeout_s, ["cat-file", "--batch"], data).stdout)
    found: dict[str, str] = {}
    for path in paths:
        line = buf.readline()
        if re.fullmatch(rb"[0-9a-f]+ blob [0-9]+", line[:-1]) is None:
            raise subprocess.CalledProcessError(1, ["cat-file", "--batch"], stderr=buf.read())
        found[path] = buf.read(int(line.split()[2])).decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        buf.read(1)
    return found


def _flat_githook(path: str) -> bool:
    name = path.removeprefix(_HOOK_DIR + SLASH)
    return name != path and name != "" and SLASH not in name


def _hook_stem_set(blobs: Mapping[str, str]) -> set[str]:
    stems: set[str] = set()
    for text in blobs.values():
        stems.update(row_manifest._hook_stems(text))  # pyright: ignore[reportPrivateUsage]
    return stems


def _named_by_hook(tree: Sequence[str], stems: set[str]) -> list[str]:
    found: list[str] = []
    for path in tree:
        stem = path.removesuffix(SUFFIX).rsplit(SLASH, 1)[-1]
        if path.endswith(SUFFIX) and not path.endswith(PACKAGE_INIT) and stem in stems:
            found.append(path.removesuffix(SUFFIX).replace(SLASH, "."))
    return found


def _runner_files_text(repo: Path, head: str, timeout_s: int, tree: Sequence[str]) -> str:
    runner_paths = [path for path in tree if path.startswith(RUNNER_FILES)]
    blobs = cat_file_batch(repo, timeout_s, head, runner_paths)
    return "\n".join(blobs[path] for path in runner_paths)


def _head_inputs(repo: Path, head: str, roots: Sequence[str], timeout_s: int) -> tuple[dict[str, str], str]:
    tree = git_paths.ls_tree_names(repo, timeout_s, head, missing="file-cap: git not found")
    wanted = list(filter(lambda p: _is_product(p, roots), tree))
    hooks = list(filter(_flat_githook, tree))
    runs = list(filter(lambda p: p.startswith(RUNNER_FILES), tree))
    blobs = cat_file_batch(repo, timeout_s, head, [*wanted, *hooks, *runs])
    named = _named_by_hook(tree, _hook_stem_set({p: blobs[p] for p in hooks}))
    return {p: blobs[p] for p in [*wanted, *hooks]}, "\n".join(["\n".join(blobs[p] for p in runs), *named])


def _pr_labels() -> list[str]:
    """Label names from the event snapshot; no event means no labels (fail closed for a waiver)."""
    return row_manifest.event_labels(os.environ.get(EVENT_ENV, ""))


def _card_id(word: str) -> str | None:
    if word.isascii() and word.startswith("t") and any(ch.isdigit() for ch in word) and "=" not in word:
        return word
    return None


def _max_n(word: str) -> int | None:
    key, eq, rest = word.partition("=")
    if not eq or key.strip().casefold() != "max":
        return None
    if not rest.isascii() or not rest.isdecimal() or int(rest) < 1:
        return None
    return int(rest)


def _waiver_pair(body: str) -> tuple[str, int] | None:
    """The one `cap-waiver: <card id> max=<N>` line; `None` when missing or malformed."""
    found: list[tuple[str, int]] = []
    for line in body.splitlines():
        key, colon, rest = line.partition(":")
        if not colon or key.strip().casefold() != "cap-waiver":
            continue
        words = rest.split()
        if len(words) != 2:
            return None
        card, cap = _card_id(words[0]), _max_n(words[1])
        if card is None or cap is None:
            return None
        found.append((card, cap))
    return found[0] if len(found) == 1 else None


def waiver_max(body: str, labels: Sequence[str]) -> int | None:
    """The approved cap, or `None` when the label, card id or max is missing (fail closed)."""
    if "cap-waiver" not in list(labels):
        return None
    pair = _waiver_pair(body)
    return None if pair is None else pair[1]


def event_waiver(body_file: str = "") -> int | None:
    """`waiver_max` from `--pr-body-file` or `GITHUB_EVENT_PATH` plus event labels."""
    return waiver_max(_pr_body(body_file), _pr_labels())


def spec_waiver(spec_text: object) -> int | None:
    """The packet cap-waiver line `cap-waiver: <card id> max=<N>`; `None` when missing or malformed."""
    text = spec_text if isinstance(spec_text, str) else ""
    pair = _waiver_pair(text)
    return None if pair is None else pair[1]


def local_waiver(spec_text: object = None) -> int | None:
    """The approved cap for a local run: the CI event pair, else the packet line; `None` fails closed."""
    approved = event_waiver()
    return approved if approved is not None else spec_waiver(spec_text)


def cap_ok(counted: Sequence[str], cap: int | None) -> bool:
    """True when the counted set fits the cap; ``None`` is the housekeeping tier."""
    return cap is None or len(counted) <= cap


def cap_line(counted: Sequence[str], cap: int | None) -> str:
    """The one-line file-cap verdict for a counted set; ``None`` is the housekeeping tier."""
    if cap is None:
        return f"{len(counted)} touched paths: the housekeeping tier skips the file cap"
    if len(counted) > cap:
        return f"{len(counted)} touched paths exceeds the {cap}-path cap; split the change"
    return f"{len(counted)} touched paths is within the {cap}-path cap"


def counted(
    changed: Sequence[str],
    *,
    repo: Path | None = None,
    base: str = "",
    head: str = "HEAD",
    spec_text: object = None,
    timeout_s: int,
) -> tuple[list[str], int | None]:
    """The paths CI counts toward the cap and that cap: bookkeeping allowlist, then waiver."""
    kept = _cap_kept(repo, base, head, changed, timeout_s)
    approved = local_waiver(spec_text)
    return kept, approved if approved is not None else row_manifest.cap_for(kept)


def _cap_kept(repo: Path | None, base: str, head: str, changed: Sequence[str], timeout_s: int) -> list[str]:
    """The changed paths minus the bookkeeping allowlist: the set CI counts toward the cap."""
    skip: set[str] = set() if repo is None else set(bookkeeping_paths(repo, base, head, list(changed), timeout_s))
    return [path for path in changed if path not in skip]


KEEP_TOML_PATH = KEEP_LIST.relative_to(ROOT).as_posix()
PIN_TEST_PATH = (ROOT / "tests" / "python" / "test_critical_path_freeze_wiring.py").relative_to(ROOT).as_posix()
_PIN_RE = re.compile(r"^KEEP_LIST_SHA256 = \"[0-9a-f]{64}\"$")
_ENTRY_RE = re.compile(r'^[ \t]*"([^"]+)",?[ \t]*\n?', re.MULTILINE)


def _blob_text(repo: Path, timeout_s: int, rev: str, path: str) -> str:
    """The blob text, or a sentinel no keep entry line matches, when git cannot read it."""
    return _blob(repo, timeout_s, rev, path) or "\x00"


def keep_removed(repo: Path, ts: int, base: str, head: str, changed: Sequence[str], body: str) -> bool:
    """True when a carded keep-list edit only removes entries of paths absent from head."""
    old, new = _blob_text(repo, ts, base, KEEP_TOML_PATH), _blob_text(repo, ts, head, KEEP_TOML_PATH)
    kept = _ENTRY_RE.sub(lambda m: "" if _blob(repo, ts, head, m.group(1)) is None else m.group(0), old)
    carded = carded_pins._carded(body)  # pyright: ignore[reportPrivateUsage]
    return all((KEEP_TOML_PATH in changed, carded, kept != old, kept == new))


def _blob(repo: Path, timeout_s: int, rev: str, path: str) -> str | None:
    """File text at ``rev:path``, or ``None`` when git show fails."""
    try:
        return _git(repo, timeout_s, "show", f"{rev}:{path}")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None


def _allow_row_only(old: str, new: str) -> bool:
    """True when only the keep-list ``allow`` rows changed."""
    try:
        left, right = dict(tomllib.loads(old)), dict(tomllib.loads(new))
    except tomllib.TOMLDecodeError:
        return False
    left_allow = left.pop("allow", None)
    right_allow = right.pop("allow", None)
    return left == right and left_allow != right_allow


def _pin_only(old: str, new: str) -> bool:
    """True when the only change is the ``KEEP_LIST_SHA256`` hex literal."""
    left, right = old.splitlines(), new.splitlines()
    if len(left) != len(right):
        return False
    changed = 0
    index = 0
    while index < len(left):
        first, second = left[index], right[index]
        index += 1
        if first == second:
            continue
        if _PIN_RE.fullmatch(first.strip()) is None or _PIN_RE.fullmatch(second.strip()) is None:
            return False
        changed += 1
    return changed > 0


def _keep_rows(repo: Path, timeout_s: int, base: str, head: str, changed: Sequence[str]) -> list[str]:
    """The keep-toml and pin-test paths whose own rule holds and that the change carries."""
    found: list[str] = []
    for path, rule in ((KEEP_TOML_PATH, _allow_row_only), (PIN_TEST_PATH, _pin_only)):
        if path not in changed:
            continue
        old, new = _blob(repo, timeout_s, base, path), _blob(repo, timeout_s, head, path)
        if old is not None and new is not None and rule(old, new):
            found.append(path)
    return found


def bookkeeping_paths(
    repo: Path, base: str, head: str, changed: Sequence[str], timeout_s: int = 60, body: str | None = None
) -> list[str]:
    """Keep-toml, pin-only, carded-pin, dead-module and allowlist paths outside the cap (shared with merge_guards)."""
    from reviewer import diff_guard  # call-time import: diff_guard imports file_cap at load time

    text = _pr_body("") if body is None else body
    carded = carded_pins.exempt(repo, base, head, changed, timeout_s, _blob, _pin_only, body=text)
    dead = diff_guard.dead_bookkeeping_paths(repo, base, head, timeout_s, changed, text)
    return [*_keep_rows(repo, timeout_s, base, head, changed), *dead, *merge_guards.bookkeeping_files(changed), *carded]


def _pr_body(body_file: str) -> str:
    """``--pr-body-file`` text when given, else the event snapshot body; no body means no part marker."""
    if body_file:
        return Path(body_file).read_text(encoding="utf-8")
    return row_manifest.event_body(os.environ.get(EVENT_ENV, ""))


def _keep_paths() -> list[str]:
    """Exact protected paths from the freeze keep list: its keep groups and allow rows (list and pin test)."""
    if not KEEP_LIST.is_file():
        return []
    doc: dict[str, Any] = tomllib.loads(KEEP_LIST.read_text(encoding="utf-8"))
    kept = [str(path) for group in dict(doc.get("keep", {})).values() for path in group]
    allowed = [str(row["path"]) for row in list(doc.get("allow", []))]
    return [*kept, *allowed]


def keep_paths() -> list[str]:
    """The freeze keep list's exact protected paths."""
    return _keep_paths()


def _tier_rows(repo: Path, timeout_s: int, base: str, head: str) -> list[tuple[str, str, str]]:
    return git_paths.diff_name_status(repo, timeout_s, f"{base}...{head}", missing="file-cap: git not found")


def _changed_lines(lines: Sequence[str], mark: str) -> list[str]:
    """The ``mark`` changed lines of a ``-U0`` diff, without the ``---``/``+++`` file headers."""
    return [line[1:] for line in lines if line.startswith(mark) and not line.startswith(mark * 3)]


def _import_edit(repo: Path, timeout_s: int, span: str, path: str) -> tuple[list[str], list[str]]:
    """One path's (removed, added) lines in ``span``; a binary or mode-only path yields two empty lists."""
    lines = _git(repo, timeout_s, "diff", "-U0", span, "--", path).splitlines()
    return _changed_lines(lines, "-"), _changed_lines(lines, "+")


def _edits(repo: Path, timeout_s: int, span: str, rows: _Rows) -> dict[str, tuple[list[str], list[str]]]:
    """Every modified path's (removed, added) lines; an added path has no entry, so it is never removal-only."""
    return {new: _import_edit(repo, timeout_s, span, new) for status, _, new in rows if status == "M"}


def _referenced(repo: Path, timeout_s: int, head: str, path: str) -> bool:
    """True when any head file names ``path`` (its file name, or its dotted module); a grep error is a stop."""
    git = shutil.which("git")
    if git is None:
        raise SystemExit("file-cap: git not found")
    needles = {path.rsplit(SLASH, 1)[-1], path.removesuffix(SUFFIX).replace(SLASH, ".")}
    pattern = [arg for needle in sorted(needles) for arg in ("-e", needle)]
    argv = [git, "-C", str(repo), "grep", "-l", "-F", *pattern, head, "--"]
    found = subprocess.run(argv, capture_output=True, check=False, timeout=timeout_s)  # noqa: S603
    if found.returncode not in (GREP_FOUND, GREP_NONE):
        raise SystemExit(f"file-cap: git grep failed for {path}")
    return found.returncode == GREP_FOUND


def _guard_conf() -> Mapping[str, Any] | None:
    """The ``[tool.gates.diff_guard]`` table: the cleanup-row approval switch; ``None`` when it is absent."""
    try:
        doc = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
        table = doc["tool"]["gates"]["diff_guard"]
    except (OSError, KeyError, TypeError, tomllib.TOMLDecodeError):
        return None
    return cast(dict[str, Any], table) if isinstance(table, dict) else None


def gate_approved(body: str, labels: Sequence[str]) -> bool:
    """True when the config switch exists and the PR body or label carries its gate-change approval."""
    conf = _guard_conf()
    return conf is not None and row_manifest.approved(body, set(labels), conf)


def _cleanup_pairs(repo: Path, timeout_s: int, base: str, head: str, rows: _Rows) -> dict[str, tuple[str, str]]:
    """Base and head text of each modified cleanup path a protected acceptance reads."""
    paths = [path for _, _, path in rows if row_manifest.cleanup_path(path)]
    return {path: pair for path in paths if (pair := _blob_pair(repo, timeout_s, base, head, path)) is not None}


def _blob_pair(repo: Path, timeout_s: int, base: str, head: str, path: str) -> tuple[str, str] | None:
    """The ``(base, head)`` blob text of one path, or ``None`` when either side is missing."""
    old, new = _blob(repo, timeout_s, base, path), _blob(repo, timeout_s, head, path)
    return None if old is None or new is None else (old, new)


def _stale_scripts(repo: Path, timeout_s: int, head: str, pairs: Mapping[str, tuple[str, str]]) -> list[str]:
    """Removed script names the head tree still references; an unreadable pair contributes no name."""
    names = [name for old, new in pairs.values() for name in row_manifest.removed_scripts(old, new)]
    return [name for name in names if _referenced(repo, timeout_s, head, name)]


def _orphan_deleted(repo: Path, base: str, timeout: int, changes: _Changes, live: Collection[str]) -> frozenset[str]:
    """Deleted tests whose imported, string-named or namesake product modules are gone (``reviewer.diff_guard``)."""
    from reviewer import diff_guard  # call-time import: diff_guard imports file_cap at load time

    return diff_guard.orphan_deleted_tests(repo, base, timeout, changes, live)


def tier(repo: Path, base: str, head: str, timeout_s: int) -> list[str]:
    """Housekeeping-tier reasons for the ``base...head`` diff; an empty list means housekeeping."""
    rows = _tier_rows(repo, timeout_s, base, head)
    edits = _edits(repo, timeout_s, f"{base}...{head}", rows)
    gone = [old for status, old, _ in rows if status == "D" and _referenced(repo, timeout_s, head, old)]
    pairs = _cleanup_pairs(repo, timeout_s, base, head, rows)
    return row_manifest.housekeeping_problems(
        rows,
        protected=_keep_paths(),
        import_edits=edits,
        referenced=gone,
        approved=gate_approved(_pr_body(""), _pr_labels()),
        blob_pairs=pairs,
        stale_scripts=_stale_scripts(repo, timeout_s, head, pairs),
    )


def _problems_paths(changed: Sequence[str], skip: set[str]) -> list[str]:
    """Cap-excluded bookkeeping paths, except a pin that is the only wiring file."""
    wires = row_manifest.wiring_files(changed)
    if not any(path not in skip for path in wires):
        skip = skip - {PIN_TEST_PATH, *wires}
    return [path for path in changed if path not in skip]


def _parser() -> argparse.ArgumentParser:
    """The ``reviewer.file_cap`` command line; every value comes from the caller."""
    parser = argparse.ArgumentParser(prog="reviewer.file_cap")
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--timeout-s", type=int, required=True)
    parser.add_argument("--pr-body-file", default="", help="PR body text for a local run; CI reads the event snapshot")
    parser.add_argument("--tier-only", action="store_true", help="print the housekeeping-tier verdict and exit")
    return parser


def _tier_only(repo: Path, args: argparse.Namespace) -> int:
    """Print the housekeeping or code tier and return the exit code."""
    reasons = tier(repo, args.base, args.head, args.timeout_s)
    for line in reasons:
        print(f"file-cap: code tier: {line}")
    print("file-cap: housekeeping tier" if not reasons else "file-cap: code tier")
    return 1 if reasons else 0


def _diff_inputs(
    repo: Path, args: argparse.Namespace, roots: Sequence[str]
) -> tuple[list[tuple[str, str]], dict[str, str], str, dict[str, str], str]:
    """The ``base...head`` changes plus each ref's product sources and runner text."""
    rows = git_paths.diff_name_status(
        repo, args.timeout_s, f"{args.base}...{args.head}", missing="file-cap: git not found"
    )
    changes = [(status[:1], new) for status, _old, new in rows]
    sources, runners = _head_inputs(repo, args.head, roots, args.timeout_s)
    base_sources, base_runners = _head_inputs(repo, args.base, roots, args.timeout_s)
    return changes, sources, runners, base_sources, base_runners


def _skip(repo: Path, args: argparse.Namespace, changes: Sequence[tuple[str, str]]) -> set[str]:
    """The bookkeeping paths that do not count toward the cap."""
    changed_paths = [path for _, path in changes]
    text = _pr_body(args.pr_body_file)
    return set(bookkeeping_paths(repo, args.base, args.head, changed_paths, args.timeout_s, text))


def _counted(changes: Sequence[tuple[str, str]], skip: set[str]) -> tuple[list[str], list[tuple[str, str]]]:
    """The counted paths and counted ``(status, path)`` changes."""
    counted_paths = [path for _, path in changes if path not in skip]
    counted_changes = [(status, path) for status, path in changes if path not in skip]
    return counted_paths, counted_changes


def _wire_sources(repo: Path, args: argparse.Namespace, sources: _Sources, paths: Sequence[str]) -> dict[str, str]:
    """Head sources plus the text of each wiring file that the row-manifest rules read."""
    wire_sources = dict(sources)
    for path in row_manifest.wiring_files(paths):
        try:
            wire_sources[path] = _git(repo, args.timeout_s, "show", f"{args.head}:{path}")
        except Exception:  # swallow-ok: missing wiring text fails the live-call check
            wire_sources[path] = ""
    return wire_sources


class _Run(NamedTuple):
    """One file-cap run: the counted changes, each ref's product sources and runner text, and the wiring text."""

    counted_paths: list[str]
    counted_changes: list[tuple[str, str]]
    problem_paths: list[str]
    sources: dict[str, str]
    runners: str
    base_sources: dict[str, str]
    base_runners: str
    wire_sources: dict[str, str]
    pr_body_file: str
    housekeeping: bool
    orphan_deleted: frozenset[str] = frozenset()


def _run_inputs(
    changes: Sequence[tuple[str, str]], sources: _Sources, roots: Sequence[str]
) -> tuple[list[str], set[str]]:
    """The changed paths and the head product module keys."""
    paths = [path for _, path in changes]
    surviving = set(map(_module_of, filter(lambda path: _is_product(path, roots), sources)))
    return paths, surviving


def _run(repo: Path, args: argparse.Namespace, roots: Sequence[str] = ROOTS) -> _Run:
    """Read one run's diff, both refs and row-manifest wiring text; print the housekeeping notice when tier is off."""
    changes, sources, runners, base_sources, base_runners = _diff_inputs(repo, args, roots)
    skip = _skip(repo, args, changes)
    counted_paths, counted_changes = _counted(changes, skip)
    paths, surviving = _run_inputs(changes, sources, roots)
    orphan_deleted = _orphan_deleted(repo, args.base, args.timeout_s, changes, surviving)
    problem_paths = _problems_paths(paths, skip - set(orphan_deleted))
    wire_sources = _wire_sources(repo, args, sources, problem_paths)
    housekeeping = not tier(repo, args.base, args.head, args.timeout_s)
    if housekeeping:
        print("file-cap: housekeeping tier: file cap and row-manifest rules skipped")
    return _Run(
        counted_paths,
        counted_changes,
        problem_paths,
        sources,
        runners,
        base_sources,
        base_runners,
        wire_sources,
        args.pr_body_file,
        housekeeping,
        orphan_deleted,
    )


def _cap(run: _Run, row_cap: int) -> int:
    """The cap the verdict enforces: the counted length on the housekeeping tier, else the row cap or a waiver."""
    if run.housekeeping:
        return len(run.counted_changes)
    approved = event_waiver(run.pr_body_file)
    return row_cap if approved is None else approved


def _manifest(run: _Run) -> list[str]:
    """The row-manifest problems on the code tier; the housekeeping tier skips every row-manifest rule."""
    if run.housekeeping:
        return []
    body = _pr_body(run.pr_body_file)
    return row_manifest.problems(
        changed=run.problem_paths, sources=run.wire_sources, body=body, orphan_deleted=run.orphan_deleted
    )


def _report(problems: Sequence[str]) -> int:
    """Print each problem and the final line; return the exit code."""
    for line in problems:
        print(f"file-cap: FAIL {line}", file=sys.stderr)
    print("file-cap: ok" if not problems else f"file-cap: {len(problems)} problem(s)")
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    """Print each problem; exit 1 when there is any."""
    args = _parser().parse_args(argv)
    repo = Path(args.repo).resolve()
    if args.tier_only:
        return _tier_only(repo, args)
    run = _run(repo, args)
    cap = _cap(run, row_manifest.cap_for(run.counted_paths))
    return _report(
        _manifest(run)
        + verdict(
            run.counted_changes,
            run.sources,
            runners=run.runners,
            cap=cap,
            base_sources=run.base_sources,
            base_runners=run.base_runners,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
