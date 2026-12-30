"""The gate contract: one machine-readable owner for every gate limit.

``gate_contract.json`` beside this module holds the limits, the untouchable paths and the phases.
Sections not used by the included checks are empty, but every section remains required by the loader.
A missing section or a non-integer limit is a ``ValueError`` naming it; nothing is guessed. Reads
only the one JSON file; no git, process, network, clock, card or secret read."""

from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any

__all__ = [
    "CONTRACT_PATH",
    "META",
    "SECTIONS",
    "gated",
    "limit",
    "load",
    "main",
    "names",
    "phase",
    "phase_gate",
    "section",
    "tool",
]

CONTRACT_PATH = Path(__file__).with_name("gate_contract.json")
SECTIONS = (
    "limits",
    "banned_apis",
    "forbidden_paths",
    "forbidden_path_exceptions",
    "untouchable_paths",
    "forbidden_imports",
    "tools",
    "designer_input",
    "labels",
    "definition_of_done",
    "phases",
    "principles",
)
META = ("version", "comment")


@functools.cache
def load(path: str | None = None) -> dict[str, Any]:
    """The parsed contract; ``ValueError`` names every missing or unknown section."""
    target = Path(path) if path else CONTRACT_PATH
    doc = json.loads(target.read_text(encoding="utf-8"))
    missing = [name for name in SECTIONS if name not in doc]
    unknown = sorted(set(doc) - set(SECTIONS) - set(META))
    if missing or unknown:
        raise ValueError(f"gate contract {target} lacks {missing} or has unknown {unknown}")
    return doc


def limit(key: str, *, path: str | None = None) -> int:
    """One integer limit from ``limits``; a bool or non-integer value is a ``ValueError``."""
    value = load(path)["limits"].get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"gate contract limit {key} is not an integer: {value!r}")
    return value


def names(section: str, *, path: str | None = None) -> tuple[str, ...]:
    """The string list in one section, such as ``banned_apis`` or ``untouchable_paths``."""
    return tuple(str(item) for item in load(path)[section])


def tool(name: str, *, path: str | None = None) -> str:
    """The pinned requirement for one gate tool, such as ``ruff==0.17.6``."""
    return f"{name}=={load(path)['tools'][name]}"


def section(name: str, *, path: str | None = None) -> dict[str, Any]:
    """One mapping section, such as ``phases`` or ``limits``; a list section is a ``ValueError``."""
    value = load(path)[name]
    if not isinstance(value, dict):
        raise ValueError(f"gate contract section {name} is not a mapping")
    return value


def phase(module: str) -> str:
    """The module's gate phase, defaulting to the contract's build phase."""
    phases = section("phases")
    return str(phases["modules"].get(module, phases["default"]))


def phase_gate(module: str, gate: str) -> int | None:
    """The phase's gate bar; disabled gates have no bar, true uses the canonical limit."""
    value = section("phases")["levels"][phase(module)][gate]
    if value is False:
        return None
    if value is True:
        return limit(gate)
    return int(value)


def gated(paths: list[str], gate: str) -> list[str]:
    """Only paths whose phase enables this gate, preserving their order."""
    return [path for path in paths if phase_gate(path, gate) is not None]


def main(argv: list[str] | None = None) -> int:
    """``gated <gate> <path>...`` prints each path whose module phase enables ``gate``, one per line."""
    import sys

    _command, gate, *paths = list(sys.argv[1:] if argv is None else argv)
    for path in gated(paths, gate):
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
