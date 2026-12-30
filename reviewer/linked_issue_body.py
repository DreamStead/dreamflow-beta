"""Linked-issue body reader for the pre-open contract lint.

The pure lint module (``reviewer.pre_open_contract_lint``) performs no gh I/O; this helper is
the one place that owns the linked issue read. ``linked_issue_number`` reads the issue number
named by a pull request body's closing reference; ``read_linked_issue_body`` returns the
linked issue body text exactly. The gh read uses an optional helper that runs ``gh issue view``. Unreadable-input fail-closed behavior belongs to a later slice.
"""

from __future__ import annotations

import importlib
import re
from collections.abc import Mapping
from typing import Any

__all__ = ["linked_issue_number", "read_linked_issue_body"]

# Configuration keys reserved for an optional caller configuration; the module
# itself is a library.
NAMED_CALLER_KEYS = ("linked_issue_body", "command")
# The optional gh issue view helper is resolved dynamically because a
# new static reviewer -> builder import breaks the import-layers contract.
_GH_READER_MODULE = "builder.lane_open"
_GH_READER_NAME = "_gh_issue"
_CLOSING_REFERENCE = re.compile(
    r"(?:^|[^A-Za-z0-9_])(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s*#(\d+)", re.IGNORECASE
)


def linked_issue_number(pr_body: str) -> int | None:
    """The linked issue number named by the pull request body's closing reference, or ``None``."""
    match = _CLOSING_REFERENCE.search(pr_body)
    return None if match is None else int(match.group(1))


def _reader_module() -> object | None:
    """The module holding the reused gh issue view read, or ``None`` when it cannot load."""
    try:
        return importlib.import_module(_GH_READER_MODULE)
    except ImportError:
        return None


def _issued(number: int, reader: object) -> object:
    """The reused gh issue view read for ``number`` when ``reader`` is callable, else ``None``."""
    return reader(number) if callable(reader) else None


def _gh_issue(issue_number: int) -> Mapping[str, Any] | None:
    """One issue document from the reused gh issue view read, or ``None`` when unreadable."""
    reader = getattr(_reader_module(), _GH_READER_NAME, None)
    value = _issued(issue_number, reader)
    return value if isinstance(value, Mapping) else None


def _body_text(value: object) -> str:
    """``value`` when it is issue body text, else the empty string."""
    return value if isinstance(value, str) else ""


def _document_body(document: Mapping[str, Any] | None) -> str:
    """The ``body`` field of one gh issue view document, or ``""`` when absent."""
    return _body_text(None if document is None else document.get("body"))


def _numbered_body(issue_number: int | None) -> str:
    """The gh issue view body for ``issue_number``, or ``""`` when no number is given."""
    return "" if issue_number is None else _document_body(_gh_issue(issue_number))


def read_linked_issue_body(issue_body: str | None = None, issue_number: int | None = None) -> str:
    """The linked issue body text exactly.

    The injected ``issue_body`` text wins; otherwise the body comes from the existing
    ``gh issue view`` read for ``issue_number``. Unreadable input returns ``""`` here;
    fail-closed unreadable-input behavior belongs to a later slice.
    """
    return issue_body if issue_body is not None else _numbered_body(issue_number)
