# pyright: strict
"""CI-owned merge status, always on.

CI, not a person, posts the ``gates-green`` commit status on a pull request head: success only when
every required gate check's latest run succeeded, failure naming any failed gate, pending while any
is missing or running. A changed module at phase P2 or above also needs the phase checks (CRAP and
changed-line coverage). A PR carrying the configured approval label with every other check green and an ``APPROVED``
review from the configured approver at that exact head SHA waives only ``diff-guard``. The workflow
runs this from the default branch.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from reviewer import phase

__all__ = ["decide", "decide_pr", "is_lane_c_approved", "main", "required_checks"]

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"
DONE = "completed"
GREEN = "success"
DONE_ROW = ("name", "status", "conclusion")
_PER_PAGE = re.compile(r"(?:[?&])per_page=(\d+)(?=&|$)")
_PAGE_PARAM = re.compile(r"([?&])page=\d+(?=&|$)")
_MAX_PAGES = 1000


def required_checks(paths: Sequence[str], table: phase.Table, base: Sequence[str], extra: Sequence[str]) -> list[str]:
    """``base`` checks, plus ``extra`` when any changed path is at a phase with a CRAP bar."""
    staged = any(phase.gates_for(path, table).get(phase.CRAP) for path in paths)
    return [*base, *extra] if staged else list(base)


def decide(runs: Sequence[tuple[str, str, str | None]], required: Sequence[str]) -> tuple[str, str]:
    """``(state, description)`` from ``(name, status, conclusion)`` runs, latest run of a name first."""
    latest: dict[str, tuple[str, str | None]] = {}
    for name, status, conclusion in runs:
        latest.setdefault(name, (status, conclusion))
    failed = [name for name in required if name in latest and latest[name][0] == DONE and latest[name][1] != GREEN]
    if failed:
        return "failure", "failed: " + ", ".join(failed)
    waiting = [name for name in required if latest.get(name, ("", None))[0] != DONE]
    if waiting:
        return "pending", "waiting: " + ", ".join(waiting)
    return GREEN, f"all {len(required)} gates green"


def is_lane_c_approved(
    labels: Sequence[str],
    reviews: Sequence[tuple[str, str, str | None]],
    head_sha: str,
    *,
    label: str,
    approver: str,
) -> bool:
    """True when ``label`` is present and ``approver``'s latest decision for ``head_sha`` is APPROVED."""
    if label not in labels:
        return False
    approved = False
    for login, state, commit_id in reviews:
        if login != approver:
            continue
        if state == "APPROVED" and commit_id == head_sha:
            approved = True
        elif state in ("CHANGES_REQUESTED", "DISMISSED"):
            approved = False
    return approved


def decide_pr(
    runs: Sequence[tuple[str, str, str | None]],
    required: Sequence[str],
    *,
    waived_check: str,
    lane_c_ok: bool,
) -> tuple[str, str]:
    """Apply ``decide``, waiving ``waived_check`` only when every other check is green and the configured approval approved."""
    remaining = [name for name in required if name != waived_check]
    other_state, other_desc = decide(runs, remaining)
    if other_state != GREEN:
        if lane_c_ok and other_state == "pending":
            return other_state, other_desc
        return decide(runs, required)
    state, desc = decide(runs, required)
    if state == "failure" and lane_c_ok and waived_check in required:
        return GREEN, f"lane-c: {len(remaining)} gates green, approved"
    return state, desc


def _gh(timeout_s: int, *args: str) -> str:
    gh = shutil.which("gh")
    if gh is None:
        raise SystemExit("gates-green: gh not found")
    return subprocess.run(  # noqa: S603
        [gh, "api", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        timeout=timeout_s,
    ).stdout


def _page_size(api: str) -> int:
    match = _PER_PAGE.search(api)
    if match is not None:
        size = int(match.group(1))
        if size > 0:
            return size
    return 100


def _page_api(api: str, page: int) -> str:
    if _PAGE_PARAM.search(api):
        return _PAGE_PARAM.sub(lambda match: f"{match.group(1)}page={page}", api, count=1)
    sep = "&" if "?" in api else "?"
    return f"{api}{sep}page={page}"


def _json_list(raw: str) -> list[Any]:
    data: Any = json.loads(raw)
    if not isinstance(data, list):
        raise SystemExit("gates-green: expected a JSON list from gh")
    return cast(list[Any], data)


def _review_rows_for_page(raw: str) -> list[dict[str, Any]]:
    return [cast(dict[str, Any], item) for item in _json_list(raw) if isinstance(item, dict)]


def _page_rows(page: list[Any]) -> list[dict[str, Any]]:
    return [cast(dict[str, Any], item) for item in page if isinstance(item, dict)]


def _flatten_pages(items: list[Any]) -> list[dict[str, Any]] | None:
    if not items:
        return None
    if not all(isinstance(page, list) for page in items):
        return None
    rows: list[dict[str, Any]] = []
    for page in items:
        rows.extend(_page_rows(cast(list[Any], page)))
    return rows


def _remaining_pages(timeout_s: int, api: str, first: list[dict[str, Any]]) -> list[dict[str, Any]]:
    size = _page_size(api)
    rows = list(first)
    previous = first
    page = 2
    while len(previous) >= size:
        if page > _MAX_PAGES:
            raise SystemExit("gates-green: reviews pagination exceeded the page limit")
        current = _review_rows_for_page(_gh(timeout_s, _page_api(api, page)))
        if not current or current == previous:
            break
        rows.extend(current)
        previous = current
        page += 1
    return rows


def _first_flat(data: list[Any]) -> list[dict[str, Any]] | None:
    if not all(isinstance(item, dict) for item in data):
        return None
    return [cast(dict[str, Any], item) for item in data]


def _maybe_remaining(timeout_s: int, api: str, first: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(first) < _page_size(api):
        return first
    return _remaining_pages(timeout_s, api, first)


def _review_items(timeout_s: int, api: str) -> list[dict[str, Any]]:
    data = _json_list(_gh(timeout_s, api, "--paginate", "--slurp"))
    if not data:
        return []
    pages = _flatten_pages(data)
    if pages is not None:
        return pages
    first = _first_flat(data)
    if first is not None:
        return _maybe_remaining(timeout_s, api, first)
    raise SystemExit("gates-green: unexpected reviews response shape from gh")


def _lane_c_ok(conf: Mapping[str, Any], at: Mapping[str, str], number: str, sha: str, timeout_s: int) -> bool:
    label = str(conf["lane_c_label"])
    pr_doc = cast(dict[str, Any], json.loads(_gh(timeout_s, str(conf["pr_api"]).format(number=number, **at))))
    raw_labels = cast(list[dict[str, Any]], pr_doc.get("labels", []))
    labels = [str(item.get("name", "")) for item in raw_labels]
    head = cast(dict[str, Any], pr_doc.get("head", {}))
    if label not in labels or str(head.get("sha", "")) != sha:
        return False
    raw_reviews = _review_items(timeout_s, str(conf["reviews_api"]).format(number=number, **at))
    reviews = [
        (
            str(cast(dict[str, Any], item["user"]).get("login", "")),
            str(item.get("state", "")),
            cast(str | None, item.get("commit_id")),
        )
        for item in raw_reviews
        if isinstance(item.get("user"), dict)
    ]
    return is_lane_c_approved(labels, reviews, sha, label=label, approver=str(conf["lane_c_approver"]))


def _file_lines(raw: str) -> list[str]:
    return [line for line in raw.splitlines() if line]


def _run_row(line: str) -> tuple[str, str, str | None] | None:
    row = line.split("\t", 2)
    if len(row) != len(DONE_ROW):
        return None
    return (row[0], row[1], row[2] or None)


def _check_runs(lines: Sequence[str]) -> list[tuple[str, str, str | None]]:
    runs: list[tuple[str, str, str | None]] = []
    for line in lines:
        row = _run_row(line)
        if row is not None:
            runs.append(row)
    return runs


def main(argv: list[str] | None = None) -> int:
    """Post the ``gates-green`` status for ``--sha`` when it heads an open pull request."""
    parser = argparse.ArgumentParser(prog="reviewer.status")
    parser.add_argument("--repo-slug", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--timeout-s", type=int, required=True)
    args = parser.parse_args(argv)
    conf = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["tool"]["gates"]
    at = {"repo": args.repo_slug, "sha": args.sha}
    pulls = _gh(args.timeout_s, conf["pulls_api"].format(**at), "-q", conf["pulls_query"].replace("{sha}", args.sha))
    numbers = pulls.split()
    if not numbers:
        print("gates-green: no open pull request heads this commit")
        return 0
    files_api = conf["files_api"].format(number=numbers[0], **at)
    raw_files = _gh(args.timeout_s, "--paginate", files_api, "-q", ".[].filename")
    files = _file_lines(raw_files)
    required = required_checks(files, phase.load(), conf["required_checks"], conf["phase_checks"])
    lines = _gh(args.timeout_s, conf["checks_api"].format(**at), "-q", conf["checks_query"]).splitlines()
    runs = _check_runs(lines)
    lane_c_ok = _lane_c_ok(conf, at, numbers[0], args.sha, args.timeout_s)
    state, description = decide_pr(runs, required, waived_check=str(conf["lane_c_waived_check"]), lane_c_ok=lane_c_ok)
    post = ["-X", "POST", conf["status_api"].format(**at), "-f", f"state={state}", "-f", f"context={conf['context']}"]
    _gh(args.timeout_s, *post, "-f", f"description={description}")
    print(f"gates-green: {state} ({description}) on PR #{numbers[0]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
