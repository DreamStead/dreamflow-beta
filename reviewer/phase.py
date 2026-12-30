# pyright: strict
"""The gate phase system.

Every module has a phase, P1 by default, read from ``gate_contract.json`` ``phases``. A ``modules``
key that ends in ``/`` sets the phase of every module under that folder; an exact path wins over a
folder. The trust gates are on at every phase: the contract's ``always_on`` list plus the CI-owned
merge status. P1 adds module-level behaviour tests only. P2 adds CRAP at the P2 bar, changed-line
coverage and the ratchets. P3 adds the strict CRAP bar, which only the cleanup sweep applies; per
PR a P3 module keeps the P2 bar. A QA pass promotes a module one phase.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = ["CONTRACT_PATH", "PHASES", "Table", "gates_for", "load", "parse", "phase_of", "promote"]

CONTRACT_PATH = Path(__file__).resolve().parents[0] / "gate_contract.json"
PHASES = ("P1", "P2", "P3")
CI_OWNED_STATUS = "ci_owned_status"
BEHAVIOUR_TESTS = "behaviour_tests"
RATCHET = "ratchet"
CRAP = "crap_max"
STABLE, POLISH = PHASES[1], PHASES[2]


@dataclass(frozen=True)
class Table:
    """The phase table: default phase, per-phase gate levels, module phases, trust gates, limits."""

    default: str
    levels: Mapping[str, Mapping[str, Any]]
    modules: Mapping[str, str]
    always_on: tuple[str, ...]
    limits: Mapping[str, Any]


def parse(doc: Mapping[str, Any]) -> Table:
    """A ``Table`` from a contract document; a missing key raises ``KeyError``."""
    phases: Mapping[str, Any] = doc["phases"]
    trust = (*(str(item) for item in phases["always_on"]), CI_OWNED_STATUS)
    return Table(
        default=str(phases["default"]),
        levels=phases["levels"],
        modules={str(key): str(value) for key, value in phases["modules"].items()},
        always_on=tuple(dict.fromkeys(trust)),
        limits=doc["limits"],
    )


def load(path: Path | None = None) -> Table:
    """The live phase table from ``gate_contract.json`` (or ``path``)."""
    return parse(json.loads((path or CONTRACT_PATH).read_text(encoding="utf-8")))


def phase_of(path: str, table: Table) -> str:
    """The module's phase: its exact key, else the longest folder key above it, else the default."""
    if path in table.modules:
        return table.modules[path]
    folders = [key for key in table.modules if key.endswith("/") and path.startswith(key)]
    return table.modules[max(folders, key=len)] if folders else table.default


def _bar(table: Table, level: str, gate: str) -> int | bool | None:
    value = table.levels[level].get(gate, False)
    if value is False or isinstance(value, str):
        return None
    if value is True:
        return int(table.limits[gate])
    return int(value)


def gates_for(path: str, table: Table, *, sweep: bool = False) -> dict[str, int | bool]:
    """Every gate on for ``path`` with its bar (``True`` for a pass/fail gate)."""
    level = phase_of(path, table)
    gates: dict[str, int | bool] = dict.fromkeys((*table.always_on, BEHAVIOUR_TESTS), True)
    for gate in table.levels[level]:
        bar = _bar(table, level, gate)
        if bar is not None:
            gates[gate] = bar
    if CRAP in gates:
        gates[RATCHET] = True
        if level == POLISH and not sweep:
            gates[CRAP] = _bar(table, STABLE, CRAP) or gates[CRAP]
    return gates


def promote(phase: str) -> str:
    """The next phase after a QA pass; P3 stays P3; an unknown phase raises ``ValueError``."""
    index = PHASES.index(phase)
    return PHASES[min(index + 1, len(PHASES) - 1)]
