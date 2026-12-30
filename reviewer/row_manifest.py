# pyright: strict
"""Row-manifest gate in front of file_cap.
Wiring files call a live entry; split rows wire in the final part (``Part: k of n``).

Live PR read: direct stdlib ``urllib.request`` HTTPS GET (cached by diff_guard); fails closed, never stale, non-secret.
"""

from __future__ import annotations

import ast
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from collections.abc import Collection, Iterable, Mapping, Sequence
from pathlib import Path
from posixpath import sep as SLASH
from typing import Any, NamedTuple, TypeGuard, cast

from reviewer import git_paths, layout

__all__ = [
    "PROTECTED_PREFIXES",
    "_gh_pull",
    "approved",
    "calls_live",
    "cap_for",
    "cleanup_path",
    "event_body",
    "event_labels",
    "housekeeping_problems",
    "is_wiring_file",
    "part_of",
    "planned_files",
    "problems",
    "removed_scripts",
    "wiring_files",
]

_WIRING_DIR, _WIRING_PREFIX, _WIRING_SUFFIX, _TESTS_PREFIX = "tests/python", "test_", "_wiring.py", "tests/"
_PRODUCT = (*layout.SEATS, "tooling")  # live-entry roots: the seats plus tooling/
_PRODUCT_PREFIXES, _NOT_LIVE = tuple(f"{root}/" for root in _PRODUCT), frozenset({"load", "find_spec"})
_PART_KEY, _PART_JOIN, _FIRST_PART, _MIN_PARTS = "part", "of", 1, 2
_CLOSERS = frozenset({"close", "closes", "closed", "fix", "fixes", "fixed", "resolve", "resolves", "resolved"})
# Housekeeping tier: protected paths never qualify.
PROTECTED_PREFIXES = (*(f"{name}/" for name in (".github", "reviewer", "contracts")), "AGENTS.md", "pyproject.toml")
_RENAME, _DELETE, _FULL_SCORE, _ISSUE, _TRAILING, _MODIFIED = "R", "D", "100", "#", ".,;)!", "M"
_REFERS, _EDITS = frozenset({"ref", "refs"}), frozenset({"A", "M"})
_DOC_SUFFIX, _DOC_DATA, _PY_SUFFIX = ".md", ("docs/", ".csv"), ".py"
_IMPORT_STARTS, _HOOK_DIR, _MODULE_FLAG = ("import ", "from "), ".githooks", "-m"
_BASELINE_DIR, _BASELINE_SUFFIX, _SCRIPTS_PATH = "reviewer", "_baseline.json", "pyproject.toml"
_Row = tuple[str, str, str]
_Edits = Mapping[str, tuple[Sequence[str], Sequence[str]]]


def _norm(path: object) -> str:
    return git_paths.unquote(str(path or "")).replace("\\", "/").strip()


def _event(event_path: str) -> object:
    """The event snapshot, or ``None`` when the path is empty or unreadable."""
    if not event_path:
        return None
    try:
        return json.loads(Path(event_path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None


LIVE_PR_API, LIVE_TIMEOUT_S = "repos/{repo}/pulls/{number}", 20
_GH_RUN = dict(capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=LIVE_TIMEOUT_S)
_LIVE_CACHE: dict[str, Mapping[str, object]] = {}


def cache_live_pull(event_path: str, pull: Mapping[str, object]) -> None:
    """Seed the live PR payload already read by diff_guard so row gates share one gh read."""
    if event_path:
        _LIVE_CACHE[event_path] = dict(pull)


def _as_dict(value: object) -> dict[str, object] | None:
    """``value`` as a string-keyed mapping, or ``None`` for another shape."""
    return cast("dict[str, object]", value) if isinstance(value, dict) else None


def _target_pair(repo: object, number: object) -> tuple[str, int] | None:
    """A non-empty repository name and integer PR number, else ``None``."""
    if not isinstance(repo, str) or not repo or not isinstance(number, int) or isinstance(number, bool):
        return None
    return repo, number


def _pull_coords(event_path: str) -> tuple[str, int] | None:
    """The event's repository name and PR number, or ``None`` when the event lacks them."""
    event = _as_dict(_event(event_path))
    if event is None:
        return None
    repository = _as_dict(event.get("repository"))
    pull = _as_dict(event.get("pull_request"))
    if repository is None or pull is None:
        return None
    return _target_pair(repository.get("full_name"), pull.get("number"))


def _log_live_fail(reason: str) -> dict[str, object]:
    print(f"row-manifest: live PR read failed: {' '.join(reason.split()) or 'unknown'}", file=sys.stderr)
    return {}


def _gh_pull(repo: str, number: int) -> Mapping[str, object]:
    from builder import spawn

    try:
        found = shutil.which("gh")
        exe = (found, "gh")[found is None]
        done = spawn.run_hidden([exe, "api", LIVE_PR_API.format(repo=repo, number=number)], **_GH_RUN)
        done.check_returncode()
        doc = _as_dict(json.loads(done.stdout))
        return cast(Mapping[str, object], (doc, {})[doc is None])
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        return _log_live_fail(type(exc).__name__)


def _http_pull(repo: str, number: int) -> Mapping[str, object]:
    def read(tok: str) -> object:
        headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {tok}"}
        headers |= {"User-Agent": "DreamFlow-row-manifest", "X-GitHub-Api-Version": "2022-11-28"}
        path = LIVE_PR_API.format(repo=repo, number=number)
        with urllib.request.urlopen(
            urllib.request.Request(f"https://api.github.com/{path}", headers=headers, method="GET"),
            timeout=LIVE_TIMEOUT_S,
        ) as response:
            return json.loads(response.read().decode("utf-8"))

    def failure(exc: Exception) -> dict[str, object]:
        reason = f"HTTP {exc.code}" if isinstance(exc, urllib.error.HTTPError) else type(exc).__name__
        return _log_live_fail(reason)

    def fetch(tok: str) -> object:
        try:
            return read(tok)
        except (OSError, ValueError, TypeError, http.client.HTTPException) as exc:
            return failure(exc)

    def finish(doc: object) -> Mapping[str, object]:
        parsed = _as_dict(doc)
        return parsed if parsed is not None else _log_live_fail("non-object")

    tok = max(os.getenv("GH_TOKEN", "").strip(), os.getenv("GITHUB_TOKEN", "").strip(), key=bool)
    if not tok:
        return _log_live_fail("missing token")
    return finish(fetch(tok))


def _live_pull(event_path: str) -> Mapping[str, object]:
    """The live PR document from the GitHub HTTPS API, or an empty mapping when the read is unavailable."""

    def coords() -> Mapping[str, object]:
        pair = _pull_coords(event_path)
        return _http_pull(*pair) if pair is not None else {}

    def keep(payload: Mapping[str, object]) -> Mapping[str, object]:
        return _LIVE_CACHE.setdefault(event_path, payload) if payload else payload

    cached = _LIVE_CACHE.get(event_path)
    return cached if cached is not None else keep(coords())


def _live_field(event_path: str, field: str) -> object:
    """One field of the live PR, or ``None`` when it cannot be read."""
    return _live_pull(event_path).get(field)


def event_body(event_path: str) -> str:
    """The live PR body when the HTTPS read answers, else empty; the stale event snapshot is never used."""
    return live if isinstance(live := _live_field(event_path, "body"), str) else ""


def _label_name(row: object) -> str | None:
    """The ``name`` of one label row, or ``None`` when the row carries no string name."""
    name = cast(dict[str, object], row).get("name") if isinstance(row, dict) else None
    return name if isinstance(name, str) else None


def _names(labels: object) -> list[str]:
    """Valid label names from a label list, else an empty list."""
    if not isinstance(labels, list):
        return []
    return [name for name in map(_label_name, cast(list[object], labels)) if name is not None]


def event_labels(event_path: str) -> list[str]:
    """Live PR label names when the HTTPS read answers, else empty; the stale event snapshot is never used."""
    return _names(_live_field(event_path, "labels"))


def is_wiring_file(path: object, *, stem: str | None = None) -> bool:
    """True when ``path`` is a row-named wiring test, optionally for ``stem``."""
    text = _norm(path)
    name = text.rsplit("/", 1)[-1]
    if text != f"{_WIRING_DIR}/{name}":
        return False
    if not (name.startswith(_WIRING_PREFIX) and name.endswith(_WIRING_SUFFIX)):
        return False
    if stem is None:
        return True
    return name == f"{_WIRING_PREFIX}{stem}{_WIRING_SUFFIX}"


def wiring_files(changed: Iterable[object], *, stem: str | None = None) -> list[str]:
    """Row-named wiring paths in ``changed``, in listed order."""
    found: list[str] = []
    seen: set[str] = set()
    for item in changed:
        text = _norm(item)
        if text and text not in seen and is_wiring_file(text, stem=stem):
            seen.add(text)
            found.append(text)
    return found


def planned_files(document: object) -> list[str]:
    """FILES from a structured row document; empty when the document is missing or invalid."""
    if document is None:
        return []
    from prep.ready_check import files_from_document

    return [_norm(item) for item in files_from_document(document) if _norm(item)]


def _product_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = (alias.name or "").split(".", 1)[0]
                if root in _PRODUCT:
                    names.add(alias.asname or root)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            root = module.split(".", 1)[0]
            if root in _PRODUCT:
                for alias in node.names:
                    names.add(alias.asname or alias.name)
    return names


def _call_name(func: ast.AST) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _uses_names(node: ast.AST, names: set[str]) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id in names:
            return True
        if isinstance(child, ast.Attribute) and child.attr in names:
            return True
    return False


def calls_live(source: str) -> bool:
    """True when ``source`` calls a product entry other than ``load`` or ``find_spec``."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    product = _product_names(tree)
    if not product:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _uses_names(node, product) and _call_name(node.func) not in _NOT_LIVE:
            return True
    return False


def _parsed_source(text: str) -> ast.AST | None:
    """``ast.parse(text)``, or ``None`` on a syntax error."""
    try:
        return ast.parse(text)
    except SyntaxError:
        return None


def _drives_git_commit(source: str) -> bool:
    """True when ``source`` parses and its string constants include both ``git`` and ``commit``."""
    tree = _parsed_source(source)
    if tree is None:
        return False
    constants = {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant)}
    return "git" in constants and "commit" in constants


def _flat_hook_path(path: str) -> bool:
    """True only for a one-segment file directly under ``.githooks``."""
    name = path.removeprefix(_HOOK_DIR + SLASH)
    return name != path and name != "" and SLASH not in name


def _wiring_stem(path: str) -> str:
    """The row stem for ``test_<stem>_wiring.py``; anything else is ``""``."""
    if not is_wiring_file(path):
        return ""
    name = path.rsplit("/", 1)[-1]
    return name[len(_WIRING_PREFIX) : -len(_WIRING_SUFFIX)]


def _hook_stems(text: str) -> set[str]:
    """Stems named after a ``-m`` flag in ``text``; an unreadable dotted name is skipped."""
    found: set[str] = set()
    for line in text.splitlines():
        tokens = line.split()
        for index, token in enumerate(tokens):
            if token == _MODULE_FLAG and index + 1 < len(tokens):
                stem, _ok = layout.split_dotted(tokens[index + 1].strip('"' + "'"))
                if stem:
                    found.add(stem)
    return found


def _hook_commit_live(wire: str, changed: Sequence[object], sources: Mapping[str, str]) -> bool:
    """True when a flat ``.githooks`` file among the changed paths execs ``-m`` for the wiring stem."""
    source = sources.get(wire, "")
    if not _drives_git_commit(source):
        return False
    stems: set[str] = set()
    for path in changed:
        text = _norm(path)
        if _flat_hook_path(text):
            stems.update(_hook_stems(sources.get(text, "")))
    return _wiring_stem(wire) in stems


def _wiring_live(wire: str, paths: Sequence[object], sources: Mapping[str, str]) -> bool:
    """True when the wiring source calls a live entry, or a flat hook execs ``-m`` for its stem."""
    return calls_live(sources.get(wire, "")) or _hook_commit_live(wire, paths, sources)


def _number(word: str) -> int | None:
    return int(word) if word.isascii() and word.isdecimal() else None


def _part_pair(words: Sequence[str]) -> tuple[int, int] | None:
    if len(words) != 3 or words[1].casefold() != _PART_JOIN:
        return None
    first, last = _number(words[0]), _number(words[2])
    if first is None or last is None or last < _MIN_PARTS or not _FIRST_PART <= first <= last:
        return None
    return first, last


def part_of(text: object) -> tuple[int, int] | None:
    """``(k, n)`` from the one ``Part: k of n`` line in ``text``; ``None`` for no marker or any malformed one.

    Whole numbers only, 1 <= k <= n and n >= 2; a second ``Part:`` line makes the marker malformed. ``None``
    means the current rule applies, so a typo fails closed.
    """
    if not isinstance(text, str):
        return None
    pairs = [
        _part_pair(rest.split())
        for key, colon, rest in (line.partition(":") for line in text.splitlines())
        if colon and key.strip().casefold() == _PART_KEY
    ]
    return pairs[0] if len(pairs) == 1 else None


def _issue_after(tokens: Sequence[str]) -> int | None:
    for token in tokens:
        if token.startswith(_ISSUE):
            return _number(token[len(_ISSUE) :].rstrip(_TRAILING))
        if "/" not in token:
            return None
    return None


def _issues(text: str, keywords: frozenset[str]) -> list[int]:
    """Issue numbers named right after one of ``keywords`` (``Fixes #7``, ``closes: #7``, ``fixed owner/repo#7``)."""
    found: list[int] = []
    for line in text.splitlines():
        tokens = line.replace(":", " ").replace(_ISSUE, " " + _ISSUE).split()
        for at, token in enumerate(tokens):
            number = _issue_after(tokens[at + 1 : at + 3]) if token.casefold() in keywords else None
            if number is not None:
                found.append(number)
    return found


def _part_problems(part: tuple[int, int], body: str) -> list[str]:
    """Closing rules for a marked part: non-final parts ``Refs`` the parent, only the final part ``Fixes`` it."""
    first, last = part
    closing = _issues(body, _CLOSERS)
    if first == last:
        return (
            []
            if closing
            else [f"part_final_no_fixes: the final part {first} of {last} must close its parent with Fixes #N"]
        )
    found: list[str] = []
    if closing:
        named = ", ".join(f"#{number}" for number in closing)
        found.append(
            f"part_closes_parent: part {first} of {last} must not close {named}; use Refs #N until the final part"
        )
    if not _issues(body, _REFERS):
        found.append(f"part_no_refs: part {first} of {last} must name its parent as Refs #N")
    return found


def cap_for(changed: Iterable[object], *, files: int | None = None, slots: int | None = None) -> int:
    """The file cap, plus a wiring slot when exactly one row-named wiring file is present."""
    if files is None or slots is None:
        from reviewer import gate_contract

        base = gate_contract.limit("files") if files is None else files
        extra = gate_contract.limit("wiring_slots") if slots is None else slots
    else:
        base = files
        extra = slots
    if len(wiring_files(changed)) == 1:
        return base + extra
    return base


def _missing_files(paths: Sequence[str], planned: Sequence[object] | None, document: object) -> list[str]:
    """FILES paths from the row that are missing from the diff."""
    wanted = [_norm(item) for item in planned] if planned is not None else planned_files(document)
    return [f"FILES path missing from the diff: {item}" for item in wanted if item not in paths]


def _part_marker_problems(body: str | None) -> list[str]:
    """Closing and Refs problems for a valid ``Part: k of n`` marker; none without one."""
    return _part_problems(part, str(body)) if (part := part_of(body)) is not None else []


def _is_non_final(part: tuple[int, int] | None) -> bool:
    """True for a part marker whose ``k`` is below its ``n``."""
    return part is not None and part[0] < part[1]


def _wiring_verdict(
    paths: Sequence[str], stem: str | None, part: tuple[int, int] | None
) -> tuple[list[str], list[str]]:
    """``(problems, wiring_paths)`` for the wiring-file rule; a non-final part may defer the rule."""
    wires = wiring_files(paths, stem=stem)
    if not wires:
        found = [] if _is_non_final(part) else ["missing row-named wiring file"]
        return found, []
    return [], wires


def _live_problems(wire: str, paths: Sequence[object], sources: Mapping[str, str] | None) -> list[str]:
    """The live-entry problem for one wiring file, or no problems."""
    if sources is not None and not _wiring_live(wire, paths, sources):
        return [f"{wire} must call a live entry point, not just load()"]
    return []


def problems(
    *,
    changed: Sequence[object],
    document: object = None,
    planned: Sequence[object] | None = None,
    stem: str | None = None,
    sources: Mapping[str, str] | None = None,
    body: str | None = None,
    orphan_deleted: Collection[str] = (),
) -> list[str]:
    """Manifest problems for a PR diff; empty means the row may proceed to file_cap."""
    paths = [_norm(item) for item in changed if _norm(item)]
    found = [*_missing_files(paths, planned, document), *_part_marker_problems(body)]
    wire_problems, wires = _wiring_verdict(paths, stem, part_of(body))
    live = [p for wire in wires if wire not in orphan_deleted for p in _live_problems(wire, paths, sources)]
    return [*found, *wire_problems, *live]


def _protected(path: str, protected: Iterable[str]) -> bool:
    folded = path.casefold()
    exact = {_norm(item).casefold() for item in protected}
    return folded in exact or any(folded.startswith(prefix.casefold()) for prefix in PROTECTED_PREFIXES)


def _dotted(path: str) -> str:
    stem = path.removesuffix(_PY_SUFFIX).removesuffix("__init__").removesuffix("/")
    return stem.replace("/", ".")


def _rename_map(rows: Sequence[tuple[str, str, str]]) -> dict[str, str]:
    return {_dotted(old): _dotted(new) for status, old, new in rows if status.startswith(_RENAME)}


def _rewrite(line: str, renames: Mapping[str, str]) -> str:
    for old, new in renames.items():
        line = re.sub(rf"(?<![\w.]){re.escape(old)}(?!\w)", new, line)
    return line


def _import_fix(edit: tuple[Sequence[str], Sequence[str]] | None, renames: Mapping[str, str]) -> bool:
    """True when every changed line is an import and the removed imports, renamed, equal the added ones."""
    if edit is None or not renames:
        return False
    removed, added = [line.strip() for line in edit[0]], [line.strip() for line in edit[1]]
    lines = removed + added
    if not lines or not all(line.startswith(_IMPORT_STARTS) for line in lines):
        return False
    return sorted(_rewrite(line, renames) for line in removed) == sorted(added) and removed != added


def _removal_only(edit: tuple[Sequence[str], Sequence[str]] | None) -> bool:
    """True when an edit removes at least one line and adds none (0-added diff)."""
    return bool(edit) and bool(edit[0]) and not edit[1]


def _clean_m_edit(path: str, edit: tuple[Sequence[str], Sequence[str]] | None, renames: Mapping[str, str]) -> bool:
    """True for a removal-only edit of any path, or a pure import rewrite on a ``.py`` path."""
    if _removal_only(edit):
        return True
    return path.endswith(_PY_SUFFIX) and _import_fix(edit, renames)


def _is_doc(path: str) -> bool:
    """True when ``path`` is a Markdown doc or a csv under the docs directory."""
    doc_dir, csv_suffix = _DOC_DATA
    return path.endswith(_DOC_SUFFIX) or (path.startswith(doc_dir) and path.endswith(csv_suffix))


def _move_problem(row: tuple[str, str, str], referenced: Iterable[str]) -> str | None:
    """Problem for a rename or delete row; ``None`` for a full-score rename or an unreferenced delete."""
    status, old, new = row
    if status.startswith(_RENAME):
        return None if status[1:] == _FULL_SCORE else f"{new}: rename below 100% similarity ({status})"
    return f"{old}: deleted file is still referenced" if old in set(referenced) else None


def _edit_problem(row: _Row, renames: Mapping[str, str], import_edits: _Edits, allow: _Allow) -> str | None:
    """Problem for one add or edit row; ``None`` when ``_clean_edit`` accepts it."""
    status, _old, new = row
    if _clean_edit(row, renames, import_edits, allow):
        return None
    return f"{new}: not a housekeeping change ({status})"


def _is_product_path(path: str) -> bool:
    """True for a product ``.py`` module path under a product root."""
    return path.endswith(_PY_SUFFIX) and path.startswith(_PRODUCT_PREFIXES)


def _deleted_modules(rows: Sequence[_Row]) -> set[str]:
    """Dotted names of product ``.py`` modules deleted in this change."""
    return {_dotted(old) for status, old, _ in rows if status == _DELETE and _is_product_path(old)}


def _proof_ok(rows: Sequence[_Row]) -> bool:
    """True when product code only shrinks: product rows are deletions only and at least one exists."""
    statuses = {status for status, old, new in rows if _is_product_path(old) or _is_product_path(new)}
    return statuses == {_DELETE}


def _clean_test(status: str, path: str, allow: _Allow) -> bool:
    """True for an added or edited test file under tests/ when the change only deletes product code."""
    return status in _EDITS and path.startswith(_TESTS_PREFIX) and path.endswith(_PY_SUFFIX) and allow.proof


def _clean_edit(row: _Row, renames: Mapping[str, str], import_edits: _Edits, allow: _Allow) -> bool:
    """True for a doc, an accepted cleanup row, a removal-only edit or a pure import rewrite."""
    status, _old, new = row
    if status in _EDITS and _is_doc(new):
        return True
    if _clean_test(status, new, allow):
        return True
    if _accepted(row, new, allow):
        return True
    return status == "M" and _clean_m_edit(new, import_edits.get(new), renames)


def _row_problem(
    row: _Row, renames: Mapping[str, str], import_edits: _Edits, referenced: Iterable[str], allow: _Allow
) -> str | None:
    """The problem for one diff row: renames and deletes go to ``_move_problem``, the rest to ``_edit_problem``."""
    status, _old, _new = row
    if status.startswith(_RENAME) or status == _DELETE:
        return _move_problem(row, referenced)
    return _edit_problem(row, renames, import_edits, allow)


class _Allow(NamedTuple):
    """The config approval plus the per-path texts, stale names, deleted modules and proof-test flag."""

    approved: bool
    pairs: Mapping[str, tuple[str, str]]
    stale: Collection[str]
    deleted: Collection[str]
    proof: bool


def cleanup_path(path: object) -> bool:
    """True for the two cleanup targets of the cleanup row: ``reviewer/*_baseline.json`` and the scripts table."""
    return _baseline_path(text := _norm(path)) or text == _SCRIPTS_PATH


def _baseline_path(path: str) -> bool:
    """True only for one-level ``reviewer/*_baseline.json``; a deeper or foreign path never qualifies."""
    name = path.rsplit(SLASH, 1)[-1]
    return path == f"{_BASELINE_DIR}/{name}" and name.endswith(_BASELINE_SUFFIX)


def _scalar_subset(new: object, old: object) -> bool:
    """True when both sides are numbers and the new one does not grow; anything else refuses."""
    return _is_number(new) and _is_number(old) and new <= old


def _is_number(value: object) -> TypeGuard[float]:
    """True for an int or float that is not a bool."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _list_subset(new: Sequence[object], old: Sequence[object]) -> bool:
    """True when every ``new`` row already appears in ``old``; an added row is growth."""
    return all(item in old for item in new)


def _dict_subset(new: Mapping[str, object], old: Mapping[str, object]) -> bool:
    """True when every ``new`` key exists in ``old`` with a value that does not grow."""
    return all(key in old and _subset(value, old[key]) for key, value in new.items())


def _subset(new: object, old: object) -> bool:
    """True when a loaded JSON value is a shrink of ``old``: no new key, row or larger number."""
    if isinstance(new, dict):
        return isinstance(old, dict) and _dict_subset(cast(dict[str, object], new), cast(dict[str, object], old))
    if isinstance(new, list):
        return isinstance(old, list) and _list_subset(cast(list[object], new), cast(list[object], old))
    return _scalar_subset(new, old)


def _baseline_shrinks(old: str, new: str) -> bool:
    """True when ``new`` is valid JSON and a strict shrink of ``old``; an unreadable side never qualifies."""
    try:
        before, after = json.loads(old), json.loads(new)
    except (TypeError, ValueError):
        return False
    return before != after and _subset(after, before)


def _scripts_tables(text: str) -> tuple[dict[str, object], dict[str, object]] | None:
    """``(document without the script rows, the script rows)``; ``None`` when the text or table is unreadable."""
    try:
        doc = tomllib.loads(text)
    except (TypeError, tomllib.TOMLDecodeError):
        return None
    project = doc.get("project")
    if not isinstance(project, dict):
        return None
    table = cast(dict[str, Any], project)
    scripts = table.get("scripts")
    if not isinstance(scripts, dict):
        return None
    rows = cast(dict[str, object], scripts)
    return {**doc, "project": {**table, "scripts": {}}}, rows


def removed_scripts(old_text: str, new_text: str) -> list[str]:
    """Script names an edit removes from ``project.scripts``; [] unless every other table and value stays."""
    before, after = _scripts_tables(old_text), _scripts_tables(new_text)
    if before is None or after is None:
        return []
    old_rows, new_rows = before[1], after[1]
    if before[0] != after[0] or _grown_scripts(old_rows, new_rows):
        return []
    return sorted(set(old_rows) - set(new_rows))


def _script_module(value: object) -> str:
    """The dotted module a ``module:attr`` script value names, or ''."""
    return (value if isinstance(value, str) else "").split(":", 1)[0].strip()


def _scripts_dead(pair: tuple[str, str], deleted: Collection[str], stale: Collection[str]) -> bool:
    """True when every removed script row names a deleted module and no removed script name is referenced."""
    names = removed_scripts(*pair)
    tables = _scripts_tables(pair[0])
    values = tables[1] if tables is not None else {}
    return bool(names) and not set(names) & set(stale) and all(_script_module(values.get(n)) in deleted for n in names)


def _grown_scripts(old_rows: Mapping[str, object], new_rows: Mapping[str, object]) -> bool:
    """True when the new scripts table adds a row or changes the value of a kept one."""
    return bool(set(new_rows) - set(old_rows)) or any(old_rows[key] != value for key, value in new_rows.items())


def _scripts_kept(old_text: str, new_text: str, stale: Collection[str]) -> bool:
    """True when the edit removes at least one script row and the head tree references none of them."""
    return bool(names := removed_scripts(old_text, new_text)) and not set(names) & set(stale)


def _word(conf: Mapping[str, object], key: str) -> str:
    """One approval config word, ``""`` when the key is absent."""
    return str(conf.get(key) or "")


def _approval_words(conf: Mapping[str, object]) -> tuple[str, str, str]:
    """The ``(flag, pattern, label)`` the config table declares, each ``""`` when absent."""
    return (_word(conf, "gate_change_flag"), _word(conf, "approval_pattern"), _word(conf, "approval_label"))


def _body_card(body: str, flag: str, pattern: str) -> bool:
    """True when the body carries the flag line and a card id matching the configured pattern."""
    return flag in body and re.search(pattern, body) is not None


def _words_ok(flag: str, pattern: str) -> bool:
    """True when the config names both the flag and the card pattern; a missing side fails closed."""
    return bool(flag) and bool(pattern)


def approved(body: str, labels: Collection[str], conf: Mapping[str, object]) -> bool:
    """True when the config approval label is on the PR or the body carries the configured gate-change card."""
    flag, pattern, label = _approval_words(conf)
    if not _words_ok(flag, pattern):
        return False
    return (bool(label) and label in labels) or _body_card(body, flag, pattern)


def _cleanup_row(row: tuple[str, str, str], approved: bool) -> bool:
    """True for a modified, in-place row on a PR the config approved as a gate change."""
    return approved and row[0] == _MODIFIED and row[1] == row[2]


def _approved_cleanup(row: tuple[str, str, str], path: str, pair: tuple[str, str], allow: _Allow) -> bool:
    """True for an approved, modified cleanup row that passes its path's shrink rule."""
    if not _cleanup_row(row, allow.approved):
        return False
    return _baseline_shrinks(*pair) if _baseline_path(path) else _scripts_kept(*pair, allow.stale)


def _accepted(row: tuple[str, str, str], path: str, allow: _Allow) -> bool:
    """True when an approved cleanup row passes, or a scripts row removal names a module deleted here."""
    pair = allow.pairs.get(path)
    if pair is None:
        return False
    if _cleanup_row(row, True) and path == _SCRIPTS_PATH and _scripts_dead(pair, allow.deleted, allow.stale):
        return True
    return _approved_cleanup(row, path, pair, allow)


def _blocked(row: tuple[str, str, str], path: str, keep: Sequence[str], allow: _Allow) -> bool:
    """True when ``path`` is protected and this row is not an approved cleanup row."""
    return _protected(path, keep) and not _accepted(row, path, allow)


def _row_paths(row: tuple[str, str, str]) -> set[str]:
    """The normalized paths one diff row names."""
    return {_norm(path) for path in row[1:] if _norm(path)}


def _protected_problems(rows: Sequence[tuple[str, str, str]], keep: Sequence[str], allow: _Allow) -> list[str]:
    """One line per protected path no approved cleanup row covers; empty means none is blocked."""
    blocked = {path for row in rows for path in _row_paths(row) if _blocked(row, path, keep, allow)}
    return sorted(f"{path}: protected file" for path in blocked)


def _row_problems(
    rows: Sequence[_Row], import_edits: _Edits | None, referenced: Iterable[str], allow: _Allow
) -> list[str]:
    """One line per row that is not a housekeeping edit."""
    renames = _rename_map(rows)
    edits = import_edits or {}
    problems = (_row_problem(row, renames, edits, referenced, allow) for row in rows)
    return [problem for problem in problems if problem]


def housekeeping_problems(
    rows: Sequence[_Row],
    *,
    protected: Iterable[str] = (),
    import_edits: _Edits | None = None,
    referenced: Iterable[str] = (),
    approved: bool = False,
    blob_pairs: Mapping[str, tuple[str, str]] | None = None,
    stale_scripts: Collection[str] = (),
) -> list[str]:
    """Why the PR is not housekeeping, one reason per row; empty means every row qualifies (fail closed)."""
    if not rows:
        return ["no changes: not housekeeping"]
    allow = _Allow(approved, blob_pairs or {}, stale_scripts, _deleted_modules(rows), _proof_ok(rows))
    blocked = _protected_problems(rows, [_norm(item) for item in protected], allow)
    return blocked or _row_problems(rows, import_edits, referenced, allow)
