"""Repo layout: the root folders that hold product code.

Checks that need to know whether a path is product code ask this module, so the folder list lives
in one place.

Exposes ``SEATS``, ``PREFIXES``, ``is_product_path``, ``product_dirs`` and ``top_modules``."""

from __future__ import annotations

import re
from pathlib import Path

SEATS: tuple[str, ...] = ("conductor", "prep", "reviewer", "builder")
PREFIXES: tuple[str, ...] = tuple(seat + "/" for seat in SEATS)
ENGINE_PREFIX = "/".join((SEATS[0], "engine", ""))


def is_product_path(rel: str, *, engine: bool = True) -> bool:
    """True when a repo-relative path (either slash) lies under a seat folder; ``engine=False`` drops the engine."""
    text = str(rel).replace("\\", "/")
    return text.startswith(PREFIXES) and (engine or not text.startswith(ENGINE_PREFIX))


def is_product_py(rel: str, *, engine: bool = True) -> bool:
    """True for a seat-folder ``.py`` path; ``engine=False`` leaves out the engine subfolder."""
    text = str(rel).replace("\\", "/")
    return is_product_path(text, engine=engine) and text.endswith(".py")


def product_dirs(root: str | Path) -> list[Path]:
    """The seat folders that exist under ``root``, in ``SEATS`` order."""
    base = Path(root)
    return [base / seat for seat in SEATS if (base / seat).is_dir()]


def top_modules(root: str | Path) -> list[Path]:
    """Every ``<seat>/<name>.py`` directly inside a seat folder, sorted by repo-relative path."""
    found: list[Path] = []
    for folder in product_dirs(root):
        found.extend(path for path in folder.glob("*.py") if path.is_file())
    return sorted(found, key=lambda path: path.as_posix())


# Packages whose directly contained modules are treated as flat modules.
FLAT_PACKAGES: tuple[str, ...] = (*SEATS, "conductor.factory_leftovers")
_LEFTOVERS = "conductor.factory_leftovers"
LEFTOVERS_DIR = _LEFTOVERS.replace(".", "/")
# Regex alternation of every flat-module folder, longest first so the leftovers folder wins.
FLAT_DIRS_PATTERN = (
    "(?:" + "|".join(re.escape(p.replace(".", "/")) for p in sorted(FLAT_PACKAGES, key=len, reverse=True)) + ")"
)


def split_dotted(name: str) -> tuple[str | None, bool]:
    """``(stem, is_package)`` for a dotted name: ``"reviewer.example"`` is ``("example", False)``.

    A bare flat package (``"reviewer"``) is ``(None, True)``; a name
    outside the seat packages is ``(None, False)``.
    """
    parts = str(name).split(".")
    if ".".join(parts[:2]) == _LEFTOVERS:
        rest = parts[2:]
    elif parts[0] in SEATS:
        rest = parts[1:]
    else:
        return None, False
    if not rest:
        return None, True
    return rest[0], False


def flat_dirs(root: str | Path) -> list[Path]:
    """The folders that hold flat modules: every folder listed in ``FLAT_PACKAGES``."""
    base = Path(root)
    return [
        base / package.replace(".", "/") for package in FLAT_PACKAGES if (base / package.replace(".", "/")).is_dir()
    ]


def flat_modules(root: str | Path) -> list[Path]:
    """Every flat ``*.py`` module (no ``__init__``), sorted by file name like the old single folder."""
    found = [path for folder in flat_dirs(root) for path in folder.glob("*.py") if path.name != "__init__.py"]
    return sorted(found, key=lambda path: path.name)


def module_file(root: str | Path, stem: str) -> Path | None:
    """The flat module file for ``stem``, or ``None`` when no seat folder has it."""
    for folder in flat_dirs(root):
        path = folder / f"{stem}.py"
        if path.is_file():
            return path
    return None


def dotted_of(root: str | Path, path: Path) -> str:
    """The dotted module name of one flat module file under ``root``."""
    return path.relative_to(Path(root)).with_suffix("").as_posix().replace("/", ".")


def locate(root: str | Path, filename: str) -> Path:
    """The flat seat-folder file named ``filename``; a missing one is spelled under the first product folder."""
    for folder in flat_dirs(root):
        path = folder / filename
        if path.is_file():
            return path
    return Path(root) / SEATS[0] / filename
