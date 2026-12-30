# pyright: strict
"""Diff guard trust gate, always on: a PR fails on changed tests, protected paths,
workflows or gates unless the configured approval holds; any failed read fails closed."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from ast import Constant, Expr, ImportFrom, parse, walk
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

if not __package__:
    _REPO_ROOT = str(Path(__file__).resolve().parents[1])
    if _REPO_ROOT not in sys.path:
        sys.path.insert(0, _REPO_ROOT)

from reviewer import file_cap, git_paths, path_refs_check, row_manifest
from reviewer.status import is_lane_c_approved

__all__ = ["CONTRACT_PATH", "body_lock_ok", "main", "protected_prefixes", "untouchable", "verdict"]

_LOCK_PREFIX = "gate-change-body-sha256:"
_LOCK_RE = re.compile(r"^gate-change-body-sha256: ([0-9a-f]{64})$")
CONTRACT_PATH = Path(__file__).resolve().parents[0] / "gate_contract.json"
PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"
TESTS = "tests"
TEST_PREFIX = "test_"
TEST_SUFFIX = ".py"
WIRING_SUFFIX = "_wiring"
WORKFLOWS = "/".join((".github", "workflows")) + "/"
GATES = "reviewer/"
CONTRACT_REL = "/".join(("reviewer", CONTRACT_PATH.name))
PRODUCT_ROOTS = tuple(root.rstrip("/") for root in file_cap.ROOTS)
_TEST_VERB = {"M": "edited", "D": "deleted", "R": "renamed", "T": "edited"}
_SHA_MARK = "diff-guard-sha"
_ROOTS_ALT = "|".join(map(re.escape, PRODUCT_ROOTS))
_STRING_RE = re.compile(rf"""(?:{_ROOTS_ALT})(?:\.[A-Za-z_]\w*)+""")


def untouchable(path: Path | None = None) -> list[str]:
    """The contract's ``untouchable_paths`` (lower-case prefixes)."""
    doc = json.loads((path or CONTRACT_PATH).read_text(encoding="utf-8"))
    return [str(item).casefold() for item in doc["untouchable_paths"]]


def _table(value: object) -> dict[str, Any]:
    """``value`` when it is a mapping, else an empty one."""
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _items(value: object) -> list[Any]:
    """``value`` when it is a list, else an empty one."""
    return cast(list[Any], value) if isinstance(value, list) else []


def _config() -> dict[str, Any]:
    """The repo's ``[tool.gates.diff_guard]`` table, or empty when the file or table is missing."""
    try:
        doc = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return _table(_table(_table(doc.get("tool")).get("gates")).get("diff_guard"))


def _conf(conf: Mapping[str, object] | None = None) -> dict[str, object]:
    """The keys from ``conf`` or the repo's ``pyproject.toml``; string keys stay strings, lists stay lists."""
    table: Mapping[str, object] = conf if conf is not None else _config()
    return dict(table)


def _text(conf: Mapping[str, object], key: str) -> str:
    """The string value at ``key``; missing or wrong-typed is empty, so it never approves."""
    value = conf.get(key, "")
    return value if isinstance(value, str) else ""


def _prefixes(conf: Mapping[str, object], key: str) -> list[str]:
    """The string prefixes at ``key``; a missing, wrong-typed or empty value fails closed."""
    return [prefix for prefix in _items(conf.get(key)) if isinstance(prefix, str) and prefix]


def _allowlist(conf: Mapping[str, object]) -> list[str]:
    """The configured allowlisted prefixes; a missing, wrong-typed or empty value fails closed."""
    return _prefixes(conf, "allowlisted_protected_prefixes")


def protected_prefixes() -> list[str]:
    """The configured allowlisted protected prefixes for the live config; the public reader callers reuse."""
    return _allowlist(_conf())


def _added(conf: Mapping[str, object], ok: bool, spec: str, pr: str) -> list[str]:
    """The prefixes where an approved gate change may also ADD a new file."""
    return _prefixes(conf, "add_ok_protected_prefixes") + ([WORKFLOWS] if all((ok, _card_ok(spec, pr, conf))) else [])


def _normalized(body: str) -> str:
    """The body text with CRLF and lone CR line endings folded to LF."""
    return body.replace("\r\n", "\n").replace("\r", "\n")


def _is_lock_line(line: str) -> bool:
    """True when ``line`` starts with the PR-body hash-lock prefix."""
    return line.strip().startswith(_LOCK_PREFIX)


def _lock_lines(body: str) -> list[str]:
    """Every body line carrying the PR-body hash-lock prefix."""
    return [line for line in _normalized(body).splitlines() if _is_lock_line(line)]


def body_lock_ok(body: str) -> bool:
    """True when ``body`` has no lock line, or exactly one well-formed line matching its own hash."""
    locks = _lock_lines(body)
    if not locks:
        return True
    if len(locks) != 1:
        return False
    match = _LOCK_RE.match(locks[0].strip())
    if match is None:
        return False
    content = "\n".join(line for line in _normalized(body).split("\n") if not _is_lock_line(line))
    return hashlib.sha256(content.encode("utf-8")).hexdigest() == match.group(1)


def _word_char(char: str) -> bool:
    """True when ``char`` is a word character that can touch a card token."""
    return bool(char) and (char.isalnum() or char == "_")


def _bounded(text: str, start: int, end: int) -> bool:
    """True when the match spans at least one character and no word character touches either end."""
    if start == end:
        return False
    return all((not _word_char(text[start - 1 : start]), not _word_char(text[end : end + 1])))


def _bounded_match(pattern: str, text: str) -> bool:
    """True when ``pattern`` matches ``text`` as a whole token, never as a substring inside a word."""
    try:
        matches = list(re.finditer(pattern, text))
    except re.error:
        return False
    return any(_bounded(text, match.start(), match.end()) for match in matches)


def _flag_ok(spec: str, conf: Mapping[str, object]) -> bool:
    """True when the configured flag text is present in ``spec``."""
    flag = _text(conf, "gate_change_flag")
    return bool(flag) and flag in spec


def _label_ok(labels: Sequence[str], conf: Mapping[str, object]) -> bool:
    """True when the configured approval label is on the PR."""
    label = _text(conf, "approval_label")
    return bool(label) and label in labels


def _card_ok(spec: str, pr_body: str, conf: Mapping[str, object]) -> bool:
    """True when a whole-token card id is in the PR body (spec only when no body) and the body lock holds."""
    pattern = _text(conf, "approval_pattern")
    if not pattern:
        return False
    text = pr_body if pr_body.strip() else spec
    return _bounded_match(pattern, text) and body_lock_ok(text)


def _two_str(login: object, state: object) -> bool:
    """True when both review fields are strings."""
    return isinstance(login, str) and isinstance(state, str)


def _commit_text(commit: object) -> str | None:
    """The commit SHA when it is a string, else None."""
    return commit if isinstance(commit, str) else None


def _from_triple(item: tuple[object, ...]) -> tuple[str, str, str | None] | None:
    """One ``(login, state, sha)`` review, or None when the triple is the wrong shape."""
    if len(item) != 3 or not _two_str(item[0], item[1]):
        return None
    return (str(item[0]), str(item[1]), _commit_text(item[2]))


def _review_tuple(user: dict[str, Any], raw: dict[str, Any]) -> tuple[str, str, str | None]:
    """Login, state, and commit SHA from one GitHub review object."""
    return (str(user.get("login", "")), str(raw.get("state", "")), _commit_text(raw.get("commit_id")))


def _as_review(item: object) -> tuple[str, str, str | None] | None:
    """One review from a GitHub review object, or None when the object has no user."""
    user = _table(_table(item).get("user"))
    if not user:
        return None
    return _review_tuple(user, _table(item))


def _one_review(item: object) -> tuple[str, str, str | None] | None:
    """One review from a triple or a GitHub object."""
    if isinstance(item, tuple):
        return _from_triple(cast(tuple[object, ...], item))
    return _as_review(item)


def _review_rows(raw: object) -> list[tuple[str, str, str | None]]:
    """Review rows in ``raw``, skipping entries that are not reviews."""
    rows: list[tuple[str, str, str | None]] = []
    if not isinstance(raw, list):
        return rows
    for item in cast(list[object], raw):
        row = _one_review(item)
        if row is not None:
            rows.append(row)
    return rows


def _sha_ok(conf: Mapping[str, object]) -> bool:
    """True when ``approver`` approved ``head_sha``. A review error is false."""
    if conf.get("review_error") is True:
        return False
    approver = _text(conf, "approver")
    head = _text(conf, "head_sha")
    if not approver or not head:
        return False
    # The marker only opens the shared lookup. The SHA compare stays in that function.
    rows = _review_rows(conf.get("reviews"))
    return is_lane_c_approved([_SHA_MARK], rows, head, label=_SHA_MARK, approver=approver)


def _legacy_ok(spec: str, labels: Sequence[str], pr_body: str, conf: Mapping[str, object]) -> bool:
    """The pre-lock rule: the flag is already checked, then the label or the card."""
    if _label_ok(labels, conf):
        return True
    return _card_ok(spec, pr_body, conf)


def _approved(spec: str, labels: Sequence[str], pr_body: str, conf: Mapping[str, object]) -> bool:
    """Flag plus card and a head-SHA review when ``approver`` is set; otherwise the legacy sources."""
    if not _flag_ok(spec, conf):
        return False
    if _text(conf, "approver"):
        return _card_ok(spec, pr_body, conf) and _sha_ok(conf)
    return _legacy_ok(spec, labels, pr_body, conf)


def _under(path: str, prefixes: Sequence[str]) -> bool:
    """Whether ``path`` starts with any of ``prefixes``, compared case-folded."""
    folded = path.casefold()
    return any(folded.startswith(prefix.casefold()) for prefix in prefixes)


def _protected_pass(
    status: str,
    path: str,
    approved: bool,
    allowlisted: Sequence[str],
    added: Sequence[str] = (),
) -> bool:
    """Whether an approved change may touch a protected path (``M`` where allowlisted, ``A`` in both)."""
    if not approved:
        return False
    if status == "A":
        return _under(path, allowlisted) and _under(path, added)
    return status == "M" and _under(path, allowlisted)


def _is_test_change(path: str, status: str) -> bool:
    """Whether the change is to an existing test: a tests-tree path with a guarded status."""
    return path.split("/", 1)[0] == TESTS and status in _TEST_VERB


def _test_frees(status: str, path: str, stale: Collection[str], tidy: bool) -> bool:
    """Whether the change frees a test: a delete in ``stale`` on any tier, or a rename on the tidy tier."""
    if status == "D":
        return path in stale
    return tidy and status == "R"


def _test_problem(path: str, status: str, tidy: bool, stale: Collection[str] = ()) -> str | None:
    """The line for a changed existing test, or None when a stale delete or a tidy-tier rename frees it."""
    if not _is_test_change(path, status):
        return None
    if _test_frees(status, path, stale, tidy):
        return None
    return f"{path}: existing test {_TEST_VERB[status]}"


def _gate_freed(status: str, approved: bool, free: bool) -> bool:
    """True when an add, a freed delete, or an approved edit may change a gate path."""
    return status == "A" or free or (approved and status == "M")


def _gate_problem(path: str, status: str, approved: bool, free: bool = False) -> str | None:
    """The line for a changed gate path, or None when an approved change may edit, add or cleanly delete it."""
    if not path.startswith(GATES):
        return None
    if _gate_freed(status, approved, free):
        return None
    return f"{path}: existing gate code changed"


def _path_problem(
    path: str,
    status: str,
    prefixes: Sequence[str],
    approved: bool,
    tidy: bool,
    stale: Collection[str] = (),
    free: bool = False,
) -> str | None:
    """The first reason outside the protected prefixes, or None when the path passes."""
    reason = _test_problem(path, status, tidy, stale)
    if reason is not None:
        return reason
    if _under(path, prefixes):
        return f"{path}: untouchable path"
    if path.startswith(WORKFLOWS):
        return f"{path}: CI workflow change"
    if path == CONTRACT_REL:
        return f"{path}: gate contract changed"
    return _gate_problem(path, status, approved, free)


def _problem(
    status: str,
    path: str,
    prefixes: Sequence[str],
    approved: bool = False,
    allowlisted: Sequence[str] = (),
    added: Sequence[str] = (),
    tidy: bool = False,
    stale: Collection[str] = (),
    freed: Collection[str] = (),
) -> str | None:
    """The first reason ``path`` is forbidden, or None when the change passes."""
    if _protected_pass(status, path, approved, allowlisted, added):
        return None
    free = status == "D" and path in freed
    return _path_problem(path, status, prefixes, approved, tidy, stale, free)


def _settings(conf: Mapping[str, object] | None) -> dict[str, object]:
    """The conf to judge with. A missing conf keeps the legacy rule even if the file names an approver."""
    settings = _conf(conf)
    if conf is None:
        settings.pop("approver", None)
    return settings


def _free_paths(freed: Collection[str], approved: bool) -> Collection[str]:
    """The freed paths when ``approved``, else empty."""
    return freed if approved else ()


def verdict(
    changes: Sequence[tuple[str, str]],
    prefixes: Sequence[str],
    *,
    spec: str = "",
    labels: Sequence[str] = (),
    pr_body: str = "",
    conf: Mapping[str, object] | None = None,
    tidy: bool = False,
    stale: Collection[str] = (),
    freed: Collection[str] = (),
) -> list[str]:
    """One line per forbidden ``(status, path)`` change, in input order; empty means the PR passes.

    ``tidy`` (a housekeeping-tier PR) lets its 100% renames through.
    ``stale`` names deleted tests freed on any tier (whose every imported product module or namesake module is
    deleted in the same PR). ``freed`` names deleted gate modules an approved change may drop;
    without approval it is ignored.
    """
    settings = _settings(conf)
    approved = _approved(spec, labels, pr_body, settings)
    allowlisted = _allowlist(settings)
    added = _added(settings, approved, spec, pr_body)
    free_paths = _free_paths(freed, approved)
    found = (
        _problem(status[:1], path, prefixes, approved, allowlisted, added, tidy, stale, free_paths)
        for status, path in changes
    )
    return list(filter(None, found))


def _flatten(rows: Sequence[tuple[str, str, str]]) -> list[tuple[str, str]]:
    """Status plus every path on each diff row; a rename keeps the old path and the new one."""
    found: list[tuple[str, str]] = []
    for status, old, new in rows:
        found.append((status[:1], old))
        if new and new != old:
            found.append((status[:1], new))
    return found


def _parse_diff(out: bytes | str) -> list[tuple[str, str]]:
    """``(status, path)`` rows from ``git diff --name-status`` NUL or legacy text."""
    return _flatten(git_paths.parse_name_status(out))


def _changes(repo: Path, base: str, head: str, timeout_s: int) -> list[tuple[str, str]]:
    git = shutil.which("git")
    if git is None:
        raise SystemExit("diff-guard: git not found")
    argv = [git, "-C", str(repo), "diff", "-z", "--name-status", "--find-renames", f"{base}...{head}"]
    out = subprocess.run(argv, capture_output=True, check=True, timeout=timeout_s).stdout  # noqa: S603
    return _parse_diff(out)


def _gate_text(key: str) -> str:
    """One string from ``[tool.gates]``; empty when the file, table, or key is missing."""
    try:
        doc = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return ""
    return _text(_table(_table(doc.get("tool")).get("gates")), key)


def _live_pull(event: Mapping[str, Any], pull: Mapping[str, Any], timeout_s: int) -> dict[str, Any]:
    """The live PR JSON from ``gh api``; empty when gh, the repo, the number or the call is unavailable."""
    repo = _repo_name(event)
    number, api, gh = pull.get("number"), _gate_text("pr_api"), shutil.which("gh")
    if not isinstance(gh, str):
        return {}
    return _live_pull_call(repo, number, api, gh, timeout_s)


def _live_pull_call(repo: str, number: object, api: str, gh: str, timeout_s: int) -> dict[str, Any]:
    if not all((repo, number, api, gh)):
        return {}
    return _live_pull_json(gh, api.format(repo=repo, number=number), timeout_s)


def _live_pull_json(gh: str, api: str, timeout_s: int) -> dict[str, Any]:
    argv = [gh, "api", api]
    try:
        out = subprocess.run(  # noqa: S603 - gh binary and the API path from config
            argv, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True, timeout=timeout_s
        ).stdout
        return _table(json.loads(out))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        return {}


def _event_map() -> dict[str, Any]:
    """The GitHub event payload, or empty when it is missing or unreadable."""
    path = os.environ.get("GITHUB_EVENT_PATH", "")
    if not path:
        return {}
    try:
        return _table(json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def _labels_of(pull: Mapping[str, Any]) -> list[str]:
    """Label names on one pull object."""
    return [str(_table(item).get("name") or "") for item in _items(pull.get("labels"))]


def _pull_now(event: Mapping[str, Any], timeout_s: int) -> dict[str, Any]:
    """The live pull when ``gh`` answers, otherwise the event snapshot."""
    snapshot = _table(event.get("pull_request"))
    live = _table(_live_pull(event, snapshot, timeout_s))
    if live:
        row_manifest.cache_live_pull(os.environ.get("GITHUB_EVENT_PATH", ""), live)
    return live or snapshot


def _loaded(timeout_s: int) -> tuple[dict[str, Any], dict[str, Any]]:
    """The event payload and the pull object ``main`` judges."""
    event = _event_map()
    return event, _pull_now(event, timeout_s)


def _repo_name(event: Mapping[str, Any]) -> str:
    """``owner/name`` from the event, or ``GITHUB_REPOSITORY`` when the event has none."""
    name = _table(event.get("repository")).get("full_name")
    if isinstance(name, str) and name:
        return name
    return os.environ.get("GITHUB_REPOSITORY", "")


def _head_sha(pull: Mapping[str, Any]) -> str:
    """The pull's head SHA, or empty when this payload has none."""
    sha = _table(pull.get("head")).get("sha", "")
    return sha if isinstance(sha, str) else ""


def _review_target(event: Mapping[str, Any], pull: Mapping[str, Any]) -> tuple[str, str] | None:
    """``(gh, reviews url)`` or None when the repo, number, template, or gh binary is missing."""
    repo = _repo_name(event)
    number = pull.get("number")
    api = _gate_text("reviews_api")
    gh = shutil.which("gh")
    if not all((repo, number, api, gh)):
        return None
    return cast(str, gh), api.format(repo=repo, number=number)


def _read_api(gh: str, api: str, timeout_s: int) -> object | None:
    """JSON from ``gh api``, or None on any failure."""
    argv = [gh, "api", api]
    try:
        out = subprocess.run(  # noqa: S603 - gh binary and the API path from config
            argv, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True, timeout=timeout_s
        ).stdout
        return json.loads(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _fetch_reviews(
    event: Mapping[str, Any], pull: Mapping[str, Any], timeout_s: int
) -> list[tuple[str, str, str | None]] | None:
    """Review rows, or None when the read failed. None fails the lock closed."""
    target = _review_target(event, pull)
    if target is None:
        return None
    payload = _read_api(target[0], target[1], timeout_s)
    if not isinstance(payload, list):
        return None
    return _review_rows(cast(list[object], payload))


def _drop_approver(conf: Mapping[str, object]) -> dict[str, object]:
    """A copy of ``conf`` without ``approver``, so the legacy rule applies."""
    return {key: value for key, value in conf.items() if key != "approver"}


def _arm(
    conf: Mapping[str, object], event: Mapping[str, Any], pull: Mapping[str, Any], timeout_s: int
) -> dict[str, object]:
    """Attach the head SHA and reviews when the lock is on. A missing head SHA leaves the legacy rule."""
    if not _text(conf, "approver"):
        return dict(conf)
    sha = _head_sha(pull)
    if not sha:
        return _drop_approver(conf)
    armed = dict(conf)
    armed["head_sha"] = sha
    reviews = _fetch_reviews(event, pull, timeout_s)
    if reviews is None:
        armed["review_error"] = True
        return armed
    armed["reviews"] = reviews
    return armed


def _housekeeping(repo: Path, base: str, head: str, timeout_s: int) -> bool:
    """True when ``file_cap.tier`` calls ``base...head`` housekeeping; any error keeps the code tier."""
    try:
        return not file_cap.tier(repo, base, head, timeout_s)
    except Exception:  # swallow-ok: an unreadable diff keeps the code tier (fail closed)
        return False


def _dotted(path: str) -> set[str]:
    """The dotted names a ``.py`` path answers to: its module, and the package when it is an ``__init__``."""
    name = file_cap._module_of(path)  # pyright: ignore[reportPrivateUsage]
    return {name, name.removesuffix(".__init__")}


def _tree_modules(tree: str | Sequence[str]) -> set[str]:
    """Every dotted module name in a ``git ls-tree -r --name-only`` listing."""
    paths = tree.splitlines() if isinstance(tree, str) else tree
    return {dotted for path in paths if path.endswith(file_cap.SUFFIX) for dotted in _dotted(path)}


def _modules(repo: Path, rev: str, timeout_s: int) -> set[str]:
    """Every dotted module name in ``rev``'s tree, read NUL-separated as UTF-8."""
    paths = git_paths.ls_tree_names(repo, timeout_s, rev, missing="diff-guard: git not found")
    return _tree_modules(paths)


def _under_product(name: str) -> bool:
    """True when the dotted ``name`` is a product root or a module under one (roots come from config)."""
    return any(name == root or name.startswith(f"{root}.") for root in PRODUCT_ROOTS)


def _product_names(text: str) -> set[str]:
    """The dotted names ``text`` imports that fall under a product root; a module never imported adds nothing."""
    return {name for name in file_cap._names(text) if _under_product(name)}  # pyright: ignore[reportPrivateUsage]


def _has_relative_import(text: str) -> bool:
    """True when ``text`` holds any relative import; ``file_cap``'s reader ignores those, so the tier fails closed."""
    try:
        tree = parse(text)
    except SyntaxError:
        return True
    return any(isinstance(node, ImportFrom) and node.level > 0 for node in walk(tree))


def _string_names(text: str) -> set[str]:
    """Dotted product module constants (comments and docstrings ignored)."""
    bare = set(map(lambda n: id(cast(Expr, n).value), filter(lambda n: isinstance(n, Expr), walk(tree := parse(text)))))
    nodes = filter(lambda n: id(n) not in bare, filter(lambda n: isinstance(n, Constant), walk(tree)))
    return set(filter(_STRING_RE.fullmatch, map(lambda n: str(cast(Constant, n).value), nodes)))


def _text_ok(text: str | None) -> bool:
    return text is not None and not _has_relative_import(text)


def _names_gone(names: set[str], surviving: Collection[str]) -> bool:
    return bool(names) and not (names & set(surviving))


def _imports_gone(text: str | None, surviving: Collection[str]) -> bool:
    """True when ``text`` imports a product module and every product module it imports is gone from the head tree."""
    if not _text_ok(text):
        return False
    return _names_gone(_product_names(cast(str, text)), surviving)


def _strings_gone(text: str | None, surviving: Collection[str]) -> bool:
    """True when ``text`` names product modules by string constant and every one is gone from the head tree."""
    if not _text_ok(text):
        return False
    return _names_gone(_string_names(cast(str, text)), surviving)


def _named_stem(path: str) -> str:
    """The module stem a test file name names, or empty when it matches neither ``test_<stem>`` pattern."""
    name = path.rsplit("/", 1)[-1]
    if not name.startswith(TEST_PREFIX) or not name.endswith(TEST_SUFFIX):
        return ""
    return name[len(TEST_PREFIX) : -len(TEST_SUFFIX)].removesuffix(WIRING_SUFFIX)


def _named_module_gone(name: str, stem: str, surviving: Collection[str]) -> bool:
    """True when ``name``'s last dotted segment is ``stem`` and the head tree lacks ``name``."""
    return name.rsplit(".", 1)[-1] == stem and name not in surviving


def _stale_by_name(text: str | None, path: str, surviving: Collection[str]) -> bool:
    """True when a deleted test is named after a product module it imports that is gone from the head tree."""
    stem = _named_stem(path)
    if not stem:
        return False
    if text is None or _has_relative_import(text):
        return False
    return any(_named_module_gone(name, stem, surviving) for name in _product_names(text))


def _stale_text(text: str | None, path: str, surviving: Collection[str]) -> bool:
    """Whether a deleted test is stale: every import gone, a string-named module gone, or its namesake."""
    return any((_imports_gone(text, surviving), _strings_gone(text, surviving), _stale_by_name(text, path, surviving)))


def _stale_test(repo: Path, base: str, path: str, surviving: Collection[str], timeout_s: int) -> bool:
    """Whether a deleted test is stale: every import gone, a string-named module gone, or its namesake."""
    text = file_cap._blob(repo, timeout_s, base, path)  # pyright: ignore[reportPrivateUsage]
    return _stale_text(text, path, surviving)


def _is_deleted_test(status: str, path: str) -> bool:
    """Whether the change deletes a test file."""
    return status == "D" and path.split("/", 1)[0] == TESTS


def _deleted_tests(changes: Sequence[tuple[str, str]]) -> list[str]:
    """The paths of the deleted tests among ``changes``."""
    return [path for status, path in changes if _is_deleted_test(status, path)]


def _stale_tests(repo: Path, base: str, head: str, changes: Sequence[tuple[str, str]], timeout_s: int) -> set[str]:
    """Deleted tests any PR may drop: every product import is gone, or the test's namesake product module is."""
    tests = _deleted_tests(changes)
    if not tests:
        return set()
    surviving = _modules(repo, head, timeout_s)
    return {path for path in tests if _stale_test(repo, base, path, surviving, timeout_s)}


def orphan_deleted_tests(
    repo: Path, base: str, timeout_s: int, changes: Sequence[tuple[str, str]], surviving: Collection[str]
) -> frozenset[str]:
    """Deleted tests ``_stale_test`` frees given the surviving module set (shared with ``file_cap``)."""
    stale = filter(lambda path: _stale_test(repo, base, path, surviving, timeout_s), _deleted_tests(changes))
    return frozenset(stale)


def _orphans_in_changed(repo: Path, base: str, head: str, timeout_s: int, changed: Sequence[str]) -> list[str]:
    """Deleted tests in ``changed`` that ``_stale_tests`` frees (a failed git read frees none)."""
    try:
        stale = _stale_tests(repo, base, head, _changes(repo, base, head, timeout_s), timeout_s)
    except (Exception, SystemExit):  # swallow-ok: an unreadable diff frees nothing
        return []
    return sorted(set(changed) & stale)


def dead_bookkeeping_paths(
    repo: Path, base: str, head: str, timeout_s: int, changed: Sequence[str], body: str
) -> list[str]:
    """Dead-module bookkeeping paths outside the cap: carded keep-entry removal and orphan test deletions."""
    keep = [file_cap.KEEP_TOML_PATH] if file_cap.keep_removed(repo, timeout_s, base, head, changed, body) else []  # pyright: ignore[reportPrivateUsage]
    return [*keep, *_orphans_in_changed(repo, base, head, timeout_s, changed)]


def _frozen_paths() -> list[str]:
    """The freeze keep list (its keep groups and allow rows); a missing or unreadable list stays empty."""
    try:
        return file_cap._keep_paths()  # pyright: ignore[reportPrivateUsage]
    except (OSError, tomllib.TOMLDecodeError):  # swallow-ok: an unreadable keep list closes the delete tier
        return []


def _tree_present(repo: Path, head: str, timeout_s: int) -> bool:
    """True when ``head``'s tree lists at least one file; an unreadable tree raises for the caller."""
    paths = git_paths.ls_tree_names(repo, timeout_s, head, missing="diff-guard: git not found")
    return bool(paths)


def _clean_search(repo: Path, head: str, path: str, timeout_s: int) -> bool:
    """True only when a non-empty head tree names ``path`` nowhere (the file_cap caller search)."""
    try:
        if not _tree_present(repo, head, timeout_s):
            return False
        return not file_cap._referenced(repo, timeout_s, head, path)  # pyright: ignore[reportPrivateUsage]
    except (OSError, subprocess.SubprocessError, SystemExit):  # swallow-ok: a search that cannot run refuses the delete
        return False


def _gate_delete(status: str, path: str) -> bool:
    """Whether the change deletes a gate module: a ``D`` row under the gate prefix."""
    return status == "D" and path.startswith(GATES)


def _deleted_gate_modules(changes: Sequence[tuple[str, str]]) -> list[str]:
    """The paths of the deleted gate modules among ``changes``."""
    return [path for status, path in changes if _gate_delete(status, path)]


def _clean_delete(repo: Path, head: str, path: str, keep: Collection[str], timeout_s: int) -> bool:
    """True when ``path`` is not keep-listed and a caller search in ``head`` names it nowhere."""
    return path not in keep and _clean_search(repo, head, path, timeout_s)


def _freed_deletes(repo: Path, head: str, changes: Sequence[tuple[str, str]], timeout_s: int) -> set[str]:
    """Deleted gate modules an approved PR may drop: not keep-listed, and a clean caller search in ``head``."""
    keep = _frozen_paths()
    if not keep:
        return set()
    deletes = _deleted_gate_modules(changes)
    return {path for path in deletes if _clean_delete(repo, head, path, keep, timeout_s)}


def _report(problems: list[str]) -> int:
    """Print each problem and return 1 when any were printed."""
    for line in problems:
        print(f"diff-guard: FAIL {line}", file=sys.stderr)
    print("diff-guard: ok" if not problems else f"diff-guard: {len(problems)} problem(s)")
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    """Print each forbidden change; exit 1 when there is any."""
    parser = argparse.ArgumentParser(prog="reviewer.diff_guard")
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--timeout-s", type=int, required=True)
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve()
    event, pull = _loaded(args.timeout_s)
    pr_body = str(pull.get("body") or "")
    spec = os.environ.get("DIFF_GUARD_SPEC", "") or pr_body
    changes = _changes(repo, args.base, args.head, args.timeout_s)
    tidy = _housekeeping(repo, args.base, args.head, args.timeout_s)
    stale = _stale_tests(repo, args.base, args.head, changes, args.timeout_s)
    freed = _freed_deletes(repo, args.head, changes, args.timeout_s)
    problems = verdict(
        changes,
        untouchable(),
        spec=spec,
        labels=_labels_of(pull),
        pr_body=pr_body,
        conf=_arm(_conf(), event, pull, args.timeout_s),
        tidy=tidy,
        stale=stale,
        freed=freed,
    )
    return _report(
        problems + path_refs_check.rule_source_gate(PYPROJECT.parent, [path for _status, path in changes], pr_body)
    )


if __name__ == "__main__":
    raise SystemExit(main())
