# pyright: strict
"""Reader for the reference permission policy file, which the included checks do not use.

Each gated action has one entry in ``reviewer/permission_policy.toml``: ``mode`` is ``card``
(stop and ask the owner for a card), ``auto`` (an automated decision that is recorded with
its reason) or ``deny``. Optional ``paths``, ``labels`` and ``tiers`` conditions say
where an entry applies; unmatched conditions fail closed as ``deny``. Optional ``params`` holds
editable values such as the card-id grammar. The hard-floor actions are pinned in code: a policy
that sets any of them to ``auto`` or omits one fails closed with :class:`PermissionPolicyError`.
Consumers read by action id; no gate or test name lives here.
"""

from __future__ import annotations

import fnmatch
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

__all__ = [
    "HARD_FLOOR",
    "MODES",
    "POLICY_PATH",
    "PermissionPolicyError",
    "decision",
    "entry",
    "load",
    "matches",
    "mode_for",
]

POLICY_PATH = Path(__file__).with_name("permission_policy.toml")
MODES = ("card", "auto", "deny")
# Non-configurable floor: these actions may only be card or deny, never auto.
HARD_FLOOR: dict[str, str] = {
    "edit_test_logic_or_assertions": "changing or removing test logic or assertions",
    "weaken_or_remove_gate_or_ci_check": "weakening or removing a gate or CI check",
    "edit_frozen_test_sha256_pin": "frozen-test sha256 pins",
    "force_push": "force-push",
    "no_verify": "--no-verify",
    "change_hooks_path": "hooksPath",
    "kill_process": "process kills",
    "close_reopen_or_label": "closes, reopens or labels",
    "merge_red": "merging red",
    "non_merge_a_merge": "non-A merge without a merge card",
}
_ACTION_KEYS = frozenset({"mode", "reason", "paths", "labels", "tiers", "params"})
_ROOT_KEYS = frozenset({"version", "actions"})
_CONDITION_KEYS = ("paths", "labels", "tiers")


class PermissionPolicyError(ValueError):
    """The permission policy file, action or condition is missing or invalid (fail closed)."""


def _nonblank(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PermissionPolicyError(f"{where} must be a non-blank string")
    return value.strip()


def _strings(value: object, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise PermissionPolicyError(f"{where} must be a list of non-blank strings")
    items = cast("list[object]", value)
    return tuple(_nonblank(item, where) for item in items)


def _mapping(value: object, where: str) -> dict[object, object]:
    if not isinstance(value, dict):
        raise PermissionPolicyError(f"{where} must be a table of non-blank strings")
    return cast("dict[object, object]", value)


def _param_key(key: object, where: str) -> str:
    if not isinstance(key, str):
        raise PermissionPolicyError(f"{where} keys must be non-blank strings")
    return _nonblank(key, f"{where} key")


def _params(value: object, where: str) -> dict[str, str]:
    if value is None:
        return {}
    table = _mapping(value, where)
    return {_param_key(key, where): _nonblank(raw, f"{where}.{key}") for key, raw in table.items()}


def _mode(value: object, action: str) -> str:
    text = _nonblank(value, f"action {action} mode")
    if text not in MODES:
        raise PermissionPolicyError(f"action {action} mode must be one of {', '.join(MODES)}")
    return text


def _entry(action: str, row: object) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise PermissionPolicyError(f"action {action} must be a table")
    data = cast("dict[str, object]", row)
    unknown = sorted(str(key) for key in set(data) - _ACTION_KEYS)
    if unknown:
        raise PermissionPolicyError(f"action {action} has unknown key(s): {', '.join(unknown)}")
    mode = _mode(data.get("mode"), action)
    reason = _nonblank(data.get("reason"), f"action {action} reason")
    result: dict[str, Any] = {
        "mode": mode,
        "reason": reason,
        "params": _params(data.get("params"), f"action {action} params"),
    }
    for key in _CONDITION_KEYS:
        result[key] = _strings(data.get(key), f"action {action} {key}")
    return result


def _floor_check(actions: Mapping[str, Mapping[str, Any]]) -> None:
    for action, label in HARD_FLOOR.items():
        row = actions.get(action)
        if row is None:
            raise PermissionPolicyError(f"hard-floor action {action} ({label}) is missing from the permission policy")
        if row["mode"] == "auto":
            raise PermissionPolicyError(f"hard-floor action {action} ({label}) cannot be auto")


def _root(doc: object, source: Path) -> dict[str, object]:
    if not isinstance(doc, dict):
        raise PermissionPolicyError(f"permission policy {source} must be a TOML table")
    root = cast("dict[str, object]", doc)
    unknown = sorted(str(key) for key in set(root) - _ROOT_KEYS)
    if unknown:
        raise PermissionPolicyError(f"permission policy {source} has unknown key(s): {', '.join(unknown)}")
    if root.get("version") != 1:
        raise PermissionPolicyError(f"permission policy {source} version must be 1")
    return root


def _raw_actions(root: Mapping[str, object], source: Path) -> dict[object, object]:
    raw = root.get("actions")
    if not isinstance(raw, dict) or not raw:
        raise PermissionPolicyError(f"permission policy {source} needs a non-empty [actions] table")
    return cast("dict[object, object]", raw)


def _actions(doc: object, source: Path) -> dict[str, dict[str, Any]]:
    raw = _raw_actions(_root(doc, source), source)
    actions: dict[str, dict[str, Any]] = {}
    for raw_name, raw_row in raw.items():
        name = _nonblank(raw_name, f"permission policy {source} action name")
        actions[name] = _entry(name, raw_row)
    _floor_check(actions)
    return actions


def load(path: str | Path | None = None) -> dict[str, Any]:
    """The validated permission policy table; missing, malformed or hard-floor auto fails closed."""
    source = Path(path) if path is not None else POLICY_PATH
    try:
        doc = tomllib.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise PermissionPolicyError(f"cannot read permission policy {source}: {exc}") from exc
    return {"version": 1, "actions": _actions(doc, source)}


def _policy_actions(policy: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if policy is None:
        loaded = load()
        return cast("Mapping[str, Any]", loaded["actions"])
    actions = policy.get("actions")
    if not isinstance(actions, Mapping):
        raise PermissionPolicyError("permission policy has no actions table")
    return cast("Mapping[str, Any]", actions)


def entry(action: str, *, policy: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """One validated action entry; unknown action or hard-floor auto raises."""
    name = _nonblank(action, "action")
    actions = _policy_actions(policy)
    row = actions.get(name)
    if not isinstance(row, Mapping):
        raise PermissionPolicyError(f"unknown permission action {name!r}")
    data = cast("Mapping[str, Any]", row)
    mode = _mode(data.get("mode"), name)
    if name in HARD_FLOOR and mode == "auto":
        raise PermissionPolicyError(f"hard-floor action {name} cannot be auto")
    return dict(data)


def _clean_path(value: str) -> str:
    return value.replace("\\", "/").strip().casefold()


def _prefix_or_exact(needle: str, normalized: str) -> bool:
    if needle.endswith("/"):
        return normalized.startswith(needle)
    return normalized == needle or normalized.startswith(needle + "/")


def _pattern_match(pattern: str, path: str) -> bool:
    normalized = _clean_path(path)
    needle = _clean_path(pattern)
    if not normalized or not needle:
        return False
    if any(char in needle for char in "*?["):
        return fnmatch.fnmatchcase(normalized, needle)
    return _prefix_or_exact(needle, normalized)


def _paths_match(patterns: Sequence[str], paths: Sequence[str]) -> bool:
    if not patterns:
        return True
    if not paths:
        return False
    return any(_pattern_match(pattern, path) for pattern in patterns for path in paths)


def _labels_match(patterns: Sequence[str], labels: Sequence[str]) -> bool:
    if not patterns:
        return True
    wanted = {pattern.casefold() for pattern in patterns}
    return any(str(label).casefold() in wanted for label in labels)


def _tiers_match(patterns: Sequence[str], tier: str) -> bool:
    if not patterns:
        return True
    wanted = {pattern.casefold() for pattern in patterns}
    return bool(tier.strip()) and tier.strip().casefold() in wanted


def matches(row: Mapping[str, Any], *, paths: Sequence[str] = (), labels: Sequence[str] = (), tier: str = "") -> bool:
    """True when every condition group the entry sets is met (AND across groups, OR inside one)."""
    path_patterns = tuple(str(item) for item in row.get("paths", ()))
    label_patterns = tuple(str(item) for item in row.get("labels", ()))
    tier_patterns = tuple(str(item) for item in row.get("tiers", ()))
    if not _paths_match(path_patterns, paths):
        return False
    if not _labels_match(label_patterns, labels):
        return False
    return _tiers_match(tier_patterns, tier)


def decision(
    action: str,
    *,
    paths: Sequence[str] = (),
    labels: Sequence[str] = (),
    tier: str = "",
    policy: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The mode, reason and hard-floor flag for one action; unmatched conditions return deny."""
    row = entry(action, policy=policy)
    hard = action in HARD_FLOOR
    if hard and row.get("mode") == "auto":
        raise PermissionPolicyError(f"hard-floor action {action} cannot be auto")
    if not matches(row, paths=paths, labels=labels, tier=tier):
        return {
            "action": action,
            "mode": "deny",
            "reason": f"action {action} policy conditions are not met",
            "matched": False,
            "hard_floor": hard,
        }
    return {
        "action": action,
        "mode": str(row.get("mode", "deny")),
        "reason": str(row.get("reason", "")),
        "matched": True,
        "hard_floor": hard,
    }


def mode_for(
    action: str,
    *,
    paths: Sequence[str] = (),
    labels: Sequence[str] = (),
    tier: str = "",
    policy: Mapping[str, Any] | None = None,
) -> str:
    """The policy mode for one action in this context (``card``, ``auto`` or fail-closed ``deny``)."""
    return str(decision(action, paths=paths, labels=labels, tier=tier, policy=policy)["mode"])
