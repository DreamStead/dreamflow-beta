# pyright: strict
"""Red-first trust gate, always on: CI, not the author, proves each new test was red.

Rules for one pull request, read from its first-parent commits:

1. A new test file (``tests/**/test_*.py``, not ``test_char_*``) must first appear in a
   test-only commit. CI runs the new tests at that commit; they must fail, and every failure
   must be an ``AssertionError`` (an error, a collection failure or another exception type is
   a wrong red).
2. The test file must not change after that commit.
3. A new module (other than ``__init__.py``) under a configured product root needs a new test file in the same PR.
4. ``test_char_*`` characterization tests may land only in a PR that touches nothing outside
   ``tests/``.

5. Housekeeping tier: when the base tip's own ``file_cap --tier-only``
   calls the PR housekeeping (100% renames, unreferenced deletes, docs, rename-forced import fixes), these
   rules are skipped. The classifier runs from a scratch worktree of the base, never the PR head; any
   failure keeps every rule (fail closed).

``check`` is the pure verdict; ``main`` gathers commits with git and runs pytest per red commit.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from json import loads
from pathlib import Path
from typing import Any, cast


def _repo_args(argv: Sequence[str]) -> list[Path]:
    """Paths given to ``--repo`` on the command line."""
    return [Path(argv[index + 1]) for index, arg in enumerate(argv[:-1]) if arg == "--repo"]


def _ensure_repo_on_path() -> None:
    """Put the checkout root on ``sys.path`` so a temp-copied gate script imports reviewer."""
    for root in [Path.cwd(), *_repo_args(sys.argv[1:])]:
        if (root / "reviewer" / "row_manifest.py").is_file():
            resolved = str(root.resolve())
            if resolved not in sys.path:
                sys.path.insert(0, resolved)
            return


_ensure_repo_on_path()

from reviewer import git_paths, linked_issue_body, pre_open_contract_lint, row_manifest  # noqa: E402

__all__ = ["Commit", "Config", "check", "junit_verdict", "load_config", "main", "own_commits", "red_commits"]

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"
TIER_MODULE = "reviewer.file_cap"  # run from the base worktree with --tier-only
TIER_SKIP = "red-first: housekeeping tier: red-first rules skipped"
PROBE_TIMEOUT_S = 120  # reading the base pyproject, before [tool.red_first] (git_timeout_s) is known
TYPINGS_PATH = Path("reviewer") / "red_first_typings.json"  # the carded waiver config, read from the base only
EVENT_ENV = "GITHUB_EVENT_PATH"
TYPING_ROOTS = ("__future__", "collections.abc", "typing", "typing_extensions")
DROPPED_MARKS = ("annotation", "returns", "type_comment")


@dataclass(frozen=True)
class Config:
    """The ``[tool.red_first]`` table: roots, prefix, exception pattern and timeouts."""

    test_root: str
    product_roots: tuple[str, ...]
    char_prefix: str
    other_exception: re.Pattern[str]
    git_timeout_s: int
    pytest_timeout_s: int


@dataclass(frozen=True)
class TypingsEdit:
    """The base branch's ``reviewer/red_first_typings.json``: the label and the body-line pattern."""

    label: str
    line: re.Pattern[str]


def load_config(text: str | None = None) -> Config:
    """``[tool.red_first]`` from ``text`` (a pyproject) or the repo pyproject; a gap raises ``KeyError``."""
    doc: dict[str, Any] = tomllib.loads(text if text is not None else PYPROJECT.read_text(encoding="utf-8"))
    table: dict[str, Any] = doc["tool"]["red_first"]
    return Config(
        test_root=str(table["test_root"]),
        product_roots=tuple(str(item) for item in table["product_roots"]),
        char_prefix=str(table["char_prefix"]),
        other_exception=re.compile(str(table["other_exception"])),
        git_timeout_s=int(table["git_timeout_s"]),
        pytest_timeout_s=int(table["pytest_timeout_s"]),
    )


@dataclass(frozen=True)
class Commit:
    """One first-parent commit of the PR and its ``(status, path)`` changes against its parent."""

    sha: str
    changes: tuple[tuple[str, str], ...]
    merge: bool = False


def own_commits(commits: Sequence[Commit], pr_paths: set[str]) -> list[Commit]:
    """Non-merge commits, each cut to the paths in the PR's own ``base...head`` diff."""
    return [
        Commit(sha=item.sha, changes=tuple(change for change in item.changes if change[1] in pr_paths))
        for item in commits
        if not item.merge
    ]


def _is_test(cfg: Config, path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return path.startswith(cfg.test_root) and name.startswith("test_") and name.endswith(".py")


def _is_char(cfg: Config, path: str) -> bool:
    return _is_test(cfg, path) and path.rsplit("/", 1)[-1].startswith(cfg.char_prefix)


def _is_new_module(cfg: Config, status: str, path: str) -> bool:
    product = path.startswith(cfg.product_roots) and path.endswith(".py")
    return status == "A" and product and not path.endswith("__init__.py")


def red_commits(commits: Sequence[Commit], cfg: Config | None = None) -> dict[str, list[str]]:
    """The red commit sha for each new non-char test file, as ``{sha: [paths]}`` in commit order."""
    conf = cfg or load_config()
    found: dict[str, list[str]] = {}
    seen: set[str] = set()
    for commit in commits:
        for status, path in commit.changes:
            if status == "A" and _is_test(conf, path) and not _is_char(conf, path) and path not in seen:
                seen.add(path)
                found.setdefault(commit.sha, []).append(path)
    return found


def check(
    commits: Sequence[Commit], *, runs: Mapping[str, str], edited_after_red: set[str], cfg: Config | None = None
) -> list[str]:
    """Every rule the PR breaks, one line each; empty means the PR passes."""
    conf = cfg or load_config()
    reds = red_commits(commits, conf)
    problems = _module_problems(conf, commits, reds) + _char_problems(conf, commits)
    by_sha = {commit.sha: commit for commit in commits}
    for sha, paths in reds.items():
        problems += _red_problems(conf, by_sha[sha], paths, runs.get(sha))
        problems += _green_lines(conf, by_sha[sha], paths, runs.get(sha))
    problems += [f"{path}: edited after its red commit" for path in sorted(edited_after_red)]
    return problems


def _module_problems(cfg: Config, commits: Sequence[Commit], reds: Mapping[str, list[str]]) -> list[str]:
    if reds:
        return []
    added = {path for commit in commits for status, path in commit.changes if _is_new_module(cfg, status, path)}
    return [f"{path}: new module with no new test file in this PR" for path in sorted(added)]


def _char_problems(cfg: Config, commits: Sequence[Commit]) -> list[str]:
    paths = {path for commit in commits for _, path in commit.changes}
    chars = sorted(path for path in paths if _is_char(cfg, path))
    if not chars or all(path.startswith(cfg.test_root) for path in paths):
        return []
    return [f"{path}: characterization tests may only land in a tests-only PR" for path in chars]


def _red_problems(cfg: Config, commit: Commit, paths: list[str], run: str | None) -> list[str]:
    names = ", ".join(paths)
    problems: list[str] = []
    if any(not path.startswith(cfg.test_root) for _, path in commit.changes):
        problems.append(f"{commit.sha}: the commit adding {names} is not test-only")
    if run is None:
        problems.append(f"{commit.sha}: red run not run for {names}")
    elif run == "wrong":
        problems.append(f"{commit.sha}: {names} must fail with AssertionError (wrong red)")
    return problems


def _renamed_from(cfg: Config, commit: Commit) -> list[str]:
    """The earlier test paths a commit deletes while adding the final name (a rename)."""
    return sorted(path for status, path in commit.changes if status == "D" and _is_test(cfg, path))


def _green_lines(cfg: Config, commit: Commit, paths: list[str], run: str | None) -> list[str]:
    """Lines for a green first appearance; a rename in the same commit names the earlier path."""
    if run != "green":
        return []
    prior = _renamed_from(cfg, commit)
    lines: list[str] = []
    for path in paths:
        if prior and path.endswith("_wiring.py"):
            lines.append(
                f"{commit.sha}: {path} first appeared already green; "
                f"first-appearance path was {', '.join(prior)}, not the final *_wiring.py name"
            )
        else:
            lines.append(f"{commit.sha}: {path} already green at the red commit")
    return lines


def junit_verdict(xml_text: str, cfg: Config | None = None) -> str:
    """``red`` (only AssertionError failures), ``green`` (nothing failed) or ``wrong``."""
    conf = cfg or load_config()
    try:
        root = ET.fromstring(xml_text)  # noqa: S314 - junit XML this gate's own pytest run wrote
    except ET.ParseError:
        return "wrong"
    if any(True for _ in root.iter("error")):
        return "wrong"
    failures = [str(node.get("message") or "") for node in root.iter("failure")]
    if not failures:
        return "green" if any(True for _ in root.iter("testcase")) else "wrong"
    for message in failures:
        other = conf.other_exception.match(message)
        if other and other.group(1).rsplit(".", 1)[-1] != "AssertionError":
            return "wrong"
    return "red"


class _Git:
    """Read-only git calls for one repo (rev-list, diff, rev-parse, show, scratch worktrees)."""

    def __init__(self, repo: Path, timeout_s: int) -> None:
        found = shutil.which("git")
        if found is None:
            raise SystemExit("red-first: git not found")
        self.bin, self.repo, self.timeout_s = found, repo, timeout_s

    def __call__(self, *args: str) -> str:
        argv = [self.bin, "-C", str(self.repo), *args]
        return subprocess.run(  # noqa: S603 - fixed git argv, no shell
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
            timeout=self.timeout_s,
        ).stdout


def _commits(git: _Git, base: str, head: str) -> list[Commit]:
    out: list[Commit] = []
    for line in git("rev-list", "--first-parent", "--reverse", "--parents", f"{base}..{head}").splitlines():
        sha, *parents = line.split()
        rows = git_paths.parse_name_status(git("diff", "-z", "--name-status", "--no-renames", f"{sha}^1", sha))
        changes = tuple((status[:1], path) for status, _old, path in rows)
        out.append(Commit(sha=sha, changes=changes, merge=len(parents) > 1))
    pr_paths = set(git_paths.nul_paths(git("diff", "-z", "--name-only", "--no-renames", f"{base}...{head}")))
    return own_commits(out, pr_paths)


def _run_red(git: _Git, cfg: Config, sha: str, paths: list[str]) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp) / "tree"
        git("worktree", "add", "--detach", str(tree), sha)
        try:
            report = Path(tmp) / "red.xml"
            argv = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts=", *paths]
            subprocess.run(  # noqa: S603 - this interpreter running pytest on the PR's own test files
                [*argv, f"--junitxml={report}"],
                cwd=tree,
                capture_output=True,
                check=False,
                timeout=cfg.pytest_timeout_s,
            )
            return junit_verdict(report.read_text(encoding="utf-8"), cfg) if report.is_file() else "wrong"
        finally:
            git("worktree", "remove", "--force", str(tree))


def _edited(git: _Git, reds: Mapping[str, list[str]], head: str) -> set[str]:
    return {
        path
        for sha, paths in reds.items()
        for path in paths
        if git("rev-parse", f"{sha}:{path}") != git("rev-parse", f"{head}:{path}")
    }


def _blob(git: _Git, rev: str, path: str) -> str | None:
    """The text of ``path`` at ``rev``, or ``None`` when git cannot read it."""
    try:
        return git("show", f"{rev}:{path}")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None


def _event_body(event_path: str) -> str:
    """The live PR body when gh answers, else the event snapshot; empty when unreadable."""
    return row_manifest.event_body(event_path)


def _event_labels(event_path: str) -> list[str]:
    """Live PR label names when gh answers, else the event snapshot; empty when unreadable."""
    return row_manifest.event_labels(event_path)


def _typings_literal(doc: object, key: str) -> str | None:
    """One string value from the waiver document; a missing key or another type is ``None``."""
    if not isinstance(doc, dict):
        return None
    values = cast("dict[str, object]", doc)
    value = values.get(key)
    return value if isinstance(value, str) else None


def _base_typings(git: _Git, base: str) -> TypingsEdit | None:
    """The base branch's waiver config; a missing file, malformed JSON or a bad pattern is ``None``."""
    try:
        doc = loads(git("show", f"{base}:{TYPINGS_PATH.as_posix()}"))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError):
        return None
    label, pattern = _typings_literal(doc, "label"), _typings_literal(doc, "line_re")
    if label is None or pattern is None:
        return None
    try:
        return TypingsEdit(label=label, line=re.compile(pattern))
    except re.error:
        return None


def _carded_rest(line: str, label: str) -> str | None:
    """The text after ``label:`` on a body line, or ``None`` for another key or no colon."""
    key, colon, rest = line.partition(":")
    if not colon or key.strip().casefold() != label.casefold():
        return None
    return rest.strip()


def _carded_pair(rest: str, pattern: re.Pattern[str]) -> tuple[str, str] | None:
    """``(path, card)`` when the text matches the configured line exactly twice; else ``None``."""
    match = pattern.fullmatch(rest)
    if match is None or match.lastindex != 2:
        return None
    return match.group(2), match.group(1)


def _carded(found: dict[str, str], rest: str | None, pattern: re.Pattern[str]) -> bool | None:
    """Add one carded path; ``False`` refuses, ``None`` means the line belongs to another key."""
    if rest is None:
        return None
    pair = _carded_pair(rest, pattern)
    if pair is None or pair[0] in found:
        return False
    found[pair[0]] = pair[1]
    return True


def waiver_paths(body: str, labels: Sequence[str], edit: TypingsEdit | None) -> dict[str, str]:
    """The path-to-card approvals a labelled body names; empty when unlabelled, malformed or duplicated."""
    if edit is None or edit.label not in list(labels):
        return {}
    found: dict[str, str] = {}
    for line in body.splitlines():
        if _carded(found, _carded_rest(line, edit.label), edit.line) is False:
            return {}
    return found


def _typing_module(module: str) -> bool:
    """True for a module under one of the typing roots whose members carry no runtime meaning here."""
    return any(module == root or module.startswith(root + ".") for root in TYPING_ROOTS)


def _assign_of(node: ast.AnnAssign, value: ast.expr) -> ast.Assign:
    """A valued annotation as the plain assignment it compiles to."""
    return ast.copy_location(ast.Assign(targets=[node.target], value=value), node)


def _all_typing(aliases: Sequence[ast.alias]) -> bool:
    """True when every imported name comes from a typing root."""
    return all(_typing_module(alias.name) for alias in aliases)


class _DropTypings(ast.NodeTransformer):
    """Drops annotations, typing imports and ``cast`` calls so only the runtime code is left."""

    def generic_visit(self, node: ast.AST) -> ast.AST:
        marks: Any = node
        for attr in DROPPED_MARKS:
            if hasattr(marks, attr):
                setattr(marks, attr, None)
        if hasattr(marks, "type_params"):
            marks.type_params = []
        return super().generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST:
        """A valued annotation becomes an assignment; a bare one becomes ``pass``."""
        value = node.value
        if value is None:
            return ast.copy_location(ast.Pass(), node)
        return self.visit(_assign_of(node, value))

    def visit_Import(self, node: ast.Import) -> ast.stmt | None:
        return None if _all_typing(node.names) else node

    def visit_ImportFrom(self, node: ast.ImportFrom) -> ast.stmt | None:
        return None if _typing_module(node.module or "") else node

    def visit_Call(self, node: ast.Call) -> ast.expr:
        self.generic_visit(node)
        return _cast_operand(node) or node


def _typing_name(node: ast.expr) -> bool:
    """True for the ``typing``/``typing_extensions`` module used as an attribute base."""
    return isinstance(node, ast.Name) and _typing_module(node.id)


def _is_cast(node: ast.expr) -> bool:
    """True for a bare ``cast`` or one reached through ``typing``/``typing_extensions``."""
    if isinstance(node, ast.Name):
        return node.id == "cast"
    return isinstance(node, ast.Attribute) and node.attr == "cast" and _typing_name(node.value)


def _cast_operand(node: ast.Call) -> ast.expr | None:
    """The value a two-argument ``cast(T, x)`` returns, or ``None`` for another call."""
    if len(node.args) == 2 and _is_cast(node.func):
        return node.args[1]
    return None


class _Rename(ast.NodeTransformer):
    """Rewrites later loads of an alias target to its source."""

    def __init__(self, renames: Mapping[str, str]) -> None:
        self.renames = renames

    def visit_Name(self, node: ast.Name) -> ast.Name:
        if isinstance(node.ctx, ast.Load) and node.id in self.renames:
            return ast.copy_location(ast.Name(id=self.renames[node.id], ctx=ast.Load()), node)
        return node

    def rename(self, stmt: ast.stmt) -> ast.stmt:
        renamed = self.visit(stmt)
        return renamed if isinstance(renamed, ast.stmt) else stmt


def _store_counts(block: Sequence[ast.stmt]) -> dict[str, int]:
    """How many times each name is stored in one statement list."""
    counts: dict[str, int] = {}
    for stmt in block:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                counts[node.id] = counts.get(node.id, 0) + 1
    return counts


def _bare_names(stmt: ast.stmt) -> tuple[ast.Name, ast.Name] | None:
    """The target and value of a one-target ``target = source`` when both are bare names."""
    if not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1:
        return None
    target, value = stmt.targets[0], stmt.value
    return (target, value) if isinstance(target, ast.Name) and isinstance(value, ast.Name) else None


def _alias_pair(stmt: ast.stmt, stores: Mapping[str, int]) -> tuple[str, str] | None:
    """``(target, source)`` for an alias whose target is stored exactly once in this block."""
    names = _bare_names(stmt)
    if names is None:
        return None
    target, value = names
    unique = target.id != value.id and stores.get(target.id) == 1
    return (target.id, value.id) if unique else None


def _collapse_nodes(items: Sequence[Any]) -> None:
    """Walk each node of a field list that is not a statement list."""
    for item in items:
        if isinstance(item, ast.AST):
            _collapse_tree(item)


def _collapse_list(node: ast.AST, field: str, value: list[Any]) -> None:
    """Rewrite one field: a statement list is collapsed, another node list is walked."""
    stmts = [item for item in value if isinstance(item, ast.stmt)]
    if stmts and len(stmts) == len(value):
        setattr(node, field, _collapse_body(stmts))
    else:
        _collapse_nodes(value)


def _collapse_tree(node: ast.AST) -> None:
    """Collapse every nested statement list (function bodies, branches, handlers)."""
    for field, value in ast.iter_fields(node):
        if isinstance(value, list):
            _collapse_list(node, field, cast("list[Any]", value))
        elif isinstance(value, ast.AST):
            _collapse_tree(value)


def _collapse_body(block: list[ast.stmt]) -> list[ast.stmt]:
    """Drop one ``target = source`` alias per block and point later loads at the source."""
    stores = _store_counts(block)
    kept: list[ast.stmt] = []
    renames: dict[str, str] = {}
    for stmt in block:
        current = _Rename(renames).rename(stmt) if renames else stmt
        pair = _alias_pair(current, stores)
        if pair is None:
            _collapse_tree(current)
            kept.append(current)
        else:
            renames[pair[0]] = pair[1]
    return kept


def _normal_form(text: str) -> str:
    """The AST text with typing marks, typing imports, casts and one-statement aliases removed."""
    tree = ast.parse(text)
    _DropTypings().visit(tree)
    _collapse_tree(tree)
    return ast.dump(tree, include_attributes=False)


def typings_only(before: str | None, after: str | None) -> bool:
    """True when ``after`` changes ``before`` only by typing marks, typing imports, casts and one alias."""
    if before is None or after is None:
        return False
    try:
        old, new = _normal_form(before), _normal_form(after)
    except (SyntaxError, ValueError):
        return False
    return old == new


def _waived(
    git: _Git, reds: Mapping[str, list[str]], head: str, edited: set[str], approved: Mapping[str, str]
) -> set[str]:
    """Accept each approved typings-only edit; a changed assertion stays in the fail set."""
    by_path = {path: sha for sha, paths in reds.items() for path in paths}
    accepted: set[str] = set()
    for path in sorted(edited & set(approved)):
        if typings_only(_blob(git, by_path[path], path), _blob(git, head, path)):
            print(f"red-first: {path} typings-only edit accepted, card {approved[path]}")
            accepted.add(path)
        else:
            print(f"red-first: {path} typings-only waiver rejected: assertions or test code changed", file=sys.stderr)
    return accepted


def _housekeeping(git: _Git, base: str, head: str) -> bool:
    """True when the base tip's classifier calls ``base...head`` housekeeping; any failure is False."""
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp) / "base"
        try:
            git("worktree", "add", "--detach", str(tree), base)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return False
        try:
            argv = [sys.executable, "-m", TIER_MODULE, "--tier-only", "--base", base, "--head", head]
            argv += ["--repo", str(git.repo), "--timeout-s", str(git.timeout_s)]
            done = subprocess.run(argv, cwd=tree, capture_output=True, check=False, timeout=git.timeout_s)  # noqa: S603
            return done.returncode == 0
        except subprocess.TimeoutExpired:
            return False
        finally:
            git("worktree", "remove", "--force", str(tree))


def _base_config(repo: Path, base: str) -> Config:
    """The base branch's ``[tool.red_first]``, so a PR cannot loosen the table that judges it."""
    probe = _Git(repo, PROBE_TIMEOUT_S)
    try:
        return load_config(probe("show", f"{base}:pyproject.toml"))
    except (subprocess.CalledProcessError, KeyError):
        return load_config((repo / "pyproject.toml").read_text(encoding="utf-8"))


def _event_document(event_path: str) -> object:
    """The parsed event snapshot, or ``None`` when the path or JSON is unreadable."""
    try:
        return loads(Path(event_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _mapping_field(value: object, key: str) -> object:
    """One field of ``value`` when it is a mapping, else ``None``."""
    return cast("dict[str, object]", value).get(key) if isinstance(value, dict) else None


def _pull_request_body(event_path: str) -> str:
    """The pull request body text from the event snapshot, or ``""`` when absent."""
    body = _mapping_field(_mapping_field(_event_document(event_path), "pull_request"), "body")
    return body if isinstance(body, str) else ""


def _linked_body(event_path: str) -> str:
    """The linked issue body named by the event body's closing reference; empty when none."""
    number = linked_issue_body.linked_issue_number(_pull_request_body(event_path))
    return linked_issue_body.read_linked_issue_body(issue_number=number)


def _changed_test_paths(cfg: Config, git: _Git, base: str, head: str) -> list[str]:
    """The changed test file paths in the pull request ``base...head`` diff."""
    names = git("diff", "--name-only", "--no-renames", f"{base}...{head}").splitlines()
    return list(filter(partial(_is_test, cfg), names))


def _contract_problems(git: _Git, cfg: Config, base: str, head: str, body: str) -> list[str]:
    """Contract-lint problems for the linked issue ``body`` over the changed test diff."""
    diff_text = git("diff", f"{base}...{head}")
    return pre_open_contract_lint.contract_lint_problems(body, diff_text, _changed_test_paths(cfg, git, base, head))


def _print_lines(lines: Sequence[str], prefix: str = "") -> None:
    """Print each line to stderr, one per line, with an optional prefix."""
    for line in lines:
        print(f"{prefix}{line}", file=sys.stderr)


def _total_line(total: int) -> str:
    """The red-first summary line for a problem count."""
    return f"red-first: {total} problem(s)" if total else "red-first: ok"


def _report(problems: Sequence[str], contract: Sequence[str]) -> int:
    """Print every red-first and contract-lint problem; exit 1 when either list is non-empty."""
    _print_lines(problems, "red-first: FAIL ")
    _print_lines(contract)
    total = len(problems) + len(contract)
    print(_total_line(total))
    return int(total > 0)


def _red_runs(git: _Git, cfg: Config, commits: Sequence[Commit]) -> tuple[dict[str, list[str]], dict[str, str]]:
    """The red commits and their pytest verdicts, keyed by commit sha."""
    reds = red_commits(commits, cfg)
    runs = {sha: _run_red(git, cfg, sha, paths) for sha, paths in reds.items()}
    return reds, runs


def _print_runs(reds: Mapping[str, list[str]], runs: Mapping[str, str]) -> None:
    """Print one red-first verdict line per red commit."""
    for sha, verdict in runs.items():
        print(f"red-first: {sha} {', '.join(reds[sha])} -> {verdict}")


def _run_gate(git: _Git, cfg: Config, base: str, head: str) -> int:
    """Run red-first rules and contract lint for one ``base..head`` range."""
    if _housekeeping(git, base, head):
        print(TIER_SKIP)
        print("red-first: ok")
        return 0
    commits = _commits(git, base, head)
    reds, runs = _red_runs(git, cfg, commits)
    _print_runs(reds, runs)
    edited = _edited(git, reds, head)
    approved = waiver_paths(
        _event_body(os.environ.get(EVENT_ENV, "")),
        _event_labels(os.environ.get(EVENT_ENV, "")),
        _base_typings(git, base),
    )
    waived = _waived(git, reds, head, edited, approved)
    problems = check(commits, runs=runs, edited_after_red=edited - waived, cfg=cfg)
    contract = _contract_problems(git, cfg, base, head, _linked_body(os.environ.get(EVENT_ENV, "")))
    return _report(problems, contract)


def main(argv: list[str] | None = None) -> int:
    """Print each broken rule; exit 1 when any rule breaks."""
    parser = argparse.ArgumentParser(prog="reviewer.red_first")
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--repo", default=".")
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve()
    cfg = _base_config(repo, args.base)
    git = _Git(repo, cfg.git_timeout_s)
    return _run_gate(git, cfg, args.base, args.head)


if __name__ == "__main__":
    raise SystemExit(main())
