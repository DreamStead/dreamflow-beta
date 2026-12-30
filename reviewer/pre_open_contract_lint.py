"""Pre-open contract lint for gate rows.

``contract_lint_problems`` checks that every boundary on a gate row's FAIL-OPEN LIST has a
dedicated strong negative RED TEST node. A strong proof is an exact ``==`` assertion, a type
check, or an exact typed ``pytest.raises``. It also reports a removed ``# pyright: strict``
header and every new escape comment (``noqa``, ``pyright: ignore``, ``type: ignore``) in changed
test diffs and the embedded RED TEST; comment detection uses ``tokenize``, so escape text inside
a string literal stays clean. The function reads only the plain values it is given: no file,
process, network, clock, git or secret access. The linked-issue reader and unreadable-input
fail-closed behavior belong to later slices; the named caller command entry only records
this library module.
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from collections.abc import Sequence
from functools import partial
from itertools import accumulate, chain, takewhile
from typing import cast

__all__ = ["contract_lint_problems"]

FAIL_PREFIX = "CONTRACT-LINT: FAIL "
MISSING_NEGATIVE_NODE = "missing-negative-node"
WEAK_NEGATIVE_NODE = "weak-negative-node"
SUBSTRING_ONLY_ASSERT = "substring-only-assert"
BARE_ASSERTION_ERROR = "bare-assertion-error"
PYRIGHT_STRICT_REMOVED = "pyright-strict-removed"
NEW_ESCAPE = "new-escape"
RED_TEST_PATH = "RED TEST"
NAMED_CALLER_KEYS = ("pre_open_contract_lint", "command")

TYPE_CHECKS = frozenset({"isinstance", "issubclass"})
GENERIC_ERRORS = frozenset({"BaseException", "Exception"})
BARE_ERRORS = frozenset({"BaseException", "Exception", "TypeError", "ValueError"})
_LIST_TITLE = "fail-open list"
_RED_TITLE = "red test"
_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*$")
_FENCE_LINE = re.compile(r"^[ \t]*(?:```|~~~)")
_FENCE_BLOCK = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
_BULLET = re.compile(r"^[ \t]*(?:[-*+]|\d+[.)])[ \t]+(.+?)[ \t]*$")
_TOKEN = re.compile(r"[a-z0-9]+")
_ERROR_NAME = re.compile(r"[A-Z][A-Za-z0-9_]*(?:Error|Exception)")
_DIFF_PREFIX = re.compile(r"^[ab]/")
_DOT_PREFIX = re.compile(r"^(?:\./)+")
_STRICT_HEADER = re.compile(r"^#[ \t]*pyright:[ \t]*strict[ \t]*$")
_ESCAPE_COMMENT = re.compile(
    r"(?<![A-Za-z0-9_])noqa(?![A-Za-z0-9_])|pyright:[ \t]*ignore|type:[ \t]*ignore", re.IGNORECASE
)
_HUNK_HEADER = re.compile(r"^@@ -([0-9]+)(?:,([0-9]+))? \+([0-9]+)(?:,([0-9]+))? @@")
_HUNK_START = "@@ "
_FILE_HEADER = "+++ "
_CONSUME = {"+": (0, 1), "-": (1, 0), " ": (1, 1), "": (1, 1), "\\": (0, 0)}
_ABSENT_ROW = (0, "", False)
_STOP_RAW = (
    "a an and as at be boundary boundaries by case cases each every fail fails fault faults "
    "for from if in is it its must named node nodes not of on only or should that the then "
    "this to when with test tests"
)
_STOP_WORDS = frozenset(_STOP_RAW.split())


def _heading_title(line: str) -> str | None:
    """The stripped lowercase title of one markdown heading, or ``None``."""
    match = _HEADING.match(line)
    return None if match is None else match.group(2).strip("*_` ").casefold()


def _heading_for(line: str, fenced: bool) -> str | None:
    """The heading title for one line unless it sits inside a code fence."""
    return None if fenced else _heading_title(line)


def _record_heading(found: list[tuple[int, str]], index: int, line: str, fenced: bool) -> None:
    """Append one line's heading title to ``found`` when it has one."""
    title = _heading_for(line, fenced)
    if title is not None:
        found.append((index, title))


def _next_fenced(fenced: bool, line: str) -> bool:
    """The fence state after one source line."""
    return fenced != bool(_FENCE_LINE.match(line))


def _headings(lines: Sequence[str]) -> list[tuple[int, str]]:
    """The ``(line index, title)`` headings outside fenced code blocks."""
    found: list[tuple[int, str]] = []
    fenced = False
    for index, line in enumerate(lines):
        _record_heading(found, index, line, fenced)
        fenced = _next_fenced(fenced, line)
    return found


def _normalized_lines(text: str) -> list[str]:
    """The text with CRLF and lone CR folded to LF and split into lines."""
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _titles(headings: Sequence[tuple[int, str]]) -> list[str]:
    """The heading titles in order."""
    return [title for _index, title in headings]


def _title_index(titles: Sequence[str], wanted: str) -> int:
    """The first index of ``wanted`` in ``titles``, or -1 when absent."""
    try:
        return list(titles).index(wanted)
    except ValueError:
        return -1


def _section_bounds(lines: Sequence[str], headings: Sequence[tuple[int, str]], position: int) -> tuple[int, int]:
    """The ``(start, end)`` line slice after one heading position."""
    index = headings[position][0]
    end = headings[position + 1][0] if position + 1 < len(headings) else len(lines)
    return index + 1, end


def _section_lines(text: str, wanted: str) -> list[str]:
    """The lines under the first heading titled ``wanted``, up to the next heading."""
    lines = _normalized_lines(text)
    headings = _headings(lines)
    position = _title_index(_titles(headings), wanted)
    if position < 0:
        return []
    start, end = _section_bounds(lines, headings, position)
    return lines[start:end]


def _bullet_item(line: str) -> str:
    """One whitespace-normalized bullet item, or the empty string for a non-bullet line."""
    match = _BULLET.match(line)
    return "" if match is None else " ".join(match.group(1).split())


def _bullets(lines: Sequence[str]) -> list[str]:
    """The non-empty bullet items of one section, in order."""
    items = [_bullet_item(line) for line in lines]
    return list(filter(None, items))


def _red_code(lines: Sequence[str]) -> str:
    """The fenced code under the RED TEST heading, else the raw section text."""
    section = "\n".join(lines)
    match = _FENCE_BLOCK.search(section)
    return match.group(1) if match is not None else section


def _parse_tree(code: str) -> ast.Module | None:
    """The parsed module, or ``None`` when the code does not parse."""
    try:
        return ast.parse(code)
    except (SyntaxError, ValueError):
        return None


def _function_name(node: ast.AST) -> str:
    """The function name for a function definition node, else the empty string."""
    return node.name if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else ""


def _is_test_def(node: ast.AST) -> bool:
    """True when one node is a test function definition."""
    return _function_name(node).startswith("test")


def _test_nodes(tree: ast.Module) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """The test function definitions in one parsed tree."""
    return cast(list[ast.FunctionDef | ast.AsyncFunctionDef], list(filter(_is_test_def, ast.walk(tree))))


def _red_nodes(code: str) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """The test functions defined in one RED TEST code block."""
    tree = _parse_tree(code)
    if tree is None:
        return []
    return _test_nodes(tree)


def _words(text: str) -> set[str]:
    """The casefolded alphanumeric words of one phrase."""
    return set(_TOKEN.findall(text.casefold()))


def _boundary_words(boundary: str) -> set[str]:
    """The meaningful words of one boundary, falling back to every word when all are stop words."""
    words = _words(boundary)
    return words - _STOP_WORDS or words


def _match_score(wanted: set[str], node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """The boundary words shared by one node name."""
    return len(wanted & _words(node.name))


def _needed(wanted: set[str]) -> int:
    """The word overlap a dedicated node name must share with one boundary."""
    return 1 + int(len(wanted) > 1)


def _scored_nodes(
    wanted: set[str], nodes: Sequence[ast.FunctionDef | ast.AsyncFunctionDef]
) -> list[tuple[int, ast.FunctionDef | ast.AsyncFunctionDef]]:
    """Each node paired with its boundary-word match score."""
    return [(_match_score(wanted, node), node) for node in nodes]


def _score_of(item: tuple[int, ast.FunctionDef | ast.AsyncFunctionDef]) -> int:
    """The score in one scored node pair."""
    return item[0]


def _best_score(scores: Sequence[tuple[int, ast.FunctionDef | ast.AsyncFunctionDef]]) -> int:
    """The highest match score among the nodes, or zero when there are none."""
    return max(map(_score_of, scores), default=0)


def _same_score(item: tuple[int, ast.FunctionDef | ast.AsyncFunctionDef], best: int) -> bool:
    """True when one scored node pair has the best score."""
    return item[0] == best


def _by_score(
    scores: Sequence[tuple[int, ast.FunctionDef | ast.AsyncFunctionDef]], best: int
) -> list[tuple[int, ast.FunctionDef | ast.AsyncFunctionDef]]:
    """The scored node pairs at the best score."""
    return list(filter(partial(_same_score, best=best), scores))


def _enough(best: int, wanted: set[str]) -> bool:
    """True when the best overlap meets the boundary's threshold."""
    return best >= _needed(wanted)


def _chosen_nodes(
    scores: Sequence[tuple[int, ast.FunctionDef | ast.AsyncFunctionDef]], best: int
) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """The nodes at the best score."""
    return [node for _score, node in _by_score(scores, best)]


def _nodes_when(
    ok: bool, scores: Sequence[tuple[int, ast.FunctionDef | ast.AsyncFunctionDef]], best: int
) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """The best-scoring nodes when ``ok``, else no nodes."""
    return _chosen_nodes(scores, best) if ok else []


def _candidate_nodes(
    boundary: str, nodes: Sequence[ast.FunctionDef | ast.AsyncFunctionDef]
) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """The nodes sharing the highest matching boundary-word count, when it reaches the threshold."""
    wanted = _boundary_words(boundary)
    scores = _scored_nodes(wanted, nodes)
    best = _best_score(scores)
    return _nodes_when(_enough(best, wanted), scores, best)


def _assert_test(node: ast.AST) -> ast.expr | None:
    """The test expression of one assert node, else ``None``."""
    return node.test if isinstance(node, ast.Assert) else None


def _present(value: object) -> bool:
    """True when ``value`` is not ``None``."""
    return value is not None


def _assert_tests(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.expr]:
    """The test expressions of every assert in one node."""
    raw = map(_assert_test, ast.walk(node))
    return cast(list[ast.expr], list(filter(_present, raw)))


def _is_eq_op(op: ast.cmpop) -> bool:
    """True for one equality comparison operator."""
    return isinstance(op, ast.Eq)


def _is_eq_compare(node: ast.AST) -> bool:
    """True when one AST node is a comparison containing ``==``."""
    if not isinstance(node, ast.Compare):
        return False
    return any(map(_is_eq_op, node.ops))


def _has_eq_compare(expr: ast.expr) -> bool:
    """True when the expression contains an exact ``==`` comparison."""
    return any(map(_is_eq_compare, ast.walk(expr)))


def _func_is_type(func: ast.expr) -> bool:
    """True for a bare ``isinstance`` or ``issubclass`` function reference."""
    if not isinstance(func, ast.Name):
        return False
    return func.id in TYPE_CHECKS


def _call_is_type(node: ast.AST) -> bool:
    """True for a call to ``isinstance`` or ``issubclass``."""
    if not isinstance(node, ast.Call):
        return False
    return _func_is_type(node.func)


def _is_type_check(expr: ast.expr) -> bool:
    """True when the expression contains an ``isinstance`` or ``issubclass`` call."""
    return any(map(_call_is_type, ast.walk(expr)))


def _strong_assert_expr(expr: ast.expr) -> bool:
    """True for an assertion expression proving equality or a type check."""
    return any((_has_eq_compare(expr), _is_type_check(expr)))


def _strong_assert(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """True when the node has an ``==`` or type-check assertion."""
    return any(map(_strong_assert_expr, _assert_tests(node)))


def _is_membership_op(op: ast.cmpop) -> bool:
    """True for an ``in`` or ``not in`` comparison operator."""
    return isinstance(op, (ast.In, ast.NotIn))


def _has_membership_op(compare: ast.Compare) -> bool:
    """True when a comparison uses ``in`` or ``not in``."""
    return any(map(_is_membership_op, compare.ops))


def _is_str_constant(node: ast.AST) -> bool:
    """True for a string literal node."""
    if not isinstance(node, ast.Constant):
        return False
    return isinstance(node.value, str)


def _compare_operands(compare: ast.Compare) -> list[ast.expr]:
    """The operands of one comparison, left first."""
    return [compare.left, *compare.comparators]


def _has_string_operand(compare: ast.Compare) -> bool:
    """True when a comparison has a string literal operand."""
    return any(map(_is_str_constant, _compare_operands(compare)))


def _has_string_membership(compare: ast.Compare) -> bool:
    """True for an ``in``/``not in`` comparison with a string literal operand."""
    return all((_has_membership_op(compare), _has_string_operand(compare)))


def _is_substring_compare(node: ast.AST) -> bool:
    """True when one AST node is a string membership comparison."""
    if not isinstance(node, ast.Compare):
        return False
    return _has_string_membership(node)


def _has_substring_expr(expr: ast.expr) -> bool:
    """True when the expression contains a string membership comparison."""
    return any(map(_is_substring_compare, ast.walk(expr)))


def _substring_assert(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """True when the node has a string membership assertion."""
    return any(map(_has_substring_expr, _assert_tests(node)))


def _attr_name(expr: ast.expr) -> str | None:
    """The attribute name of an attribute expression, else ``None``."""
    return expr.attr if isinstance(expr, ast.Attribute) else None


def _first_name(expr: ast.expr) -> str | None:
    """The simple exception type name of one ``pytest.raises`` first argument."""
    return expr.id if isinstance(expr, ast.Name) else _attr_name(expr)


def _is_raises_func(func: ast.expr) -> bool:
    """True when the called function is a ``raises`` helper."""
    return ast.unparse(func).endswith("raises")


def _first_arg(call: ast.Call) -> ast.expr | None:
    """The first positional argument of one call, if any."""
    return call.args[0] if call.args else None


def _raises_arg_name(call: ast.Call) -> str | None:
    """The exception type named by one call's first positional argument."""
    arg = _first_arg(call)
    return None if arg is None else _first_name(arg)


def _raises_name(call: ast.Call) -> str | None:
    """The exception type named in a ``pytest.raises`` call, or ``None`` for another call."""
    if not _is_raises_func(call.func):
        return None
    return _raises_arg_name(call)


def _call_raises_name(node: ast.AST) -> str | None:
    """The raised exception type when one AST node is a raises call."""
    if not isinstance(node, ast.Call):
        return None
    return _raises_name(node)


def _present_name(value: str | None) -> bool:
    """True when an optional exception name is present."""
    return value is not None


def _raised_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """The exception type names in the node's ``pytest.raises`` calls."""
    found = map(_call_raises_name, ast.walk(node))
    return set(cast(list[str], list(filter(_present_name, found))))


def _has_typed_word(boundary: str) -> bool:
    """True when a boundary asks for a typed error in words."""
    return "typed" in _words(boundary)


def _has_error_name(boundary: str) -> bool:
    """True when a boundary names an exception class."""
    return bool(_ERROR_NAME.search(boundary))


def _typed_boundary(boundary: str) -> bool:
    """True when the boundary asks for a typed error."""
    return any((_has_typed_word(boundary), _has_error_name(boundary)))


def _requested_names(boundary: str) -> set[str]:
    """The exception class names a boundary asks for."""
    return set(_ERROR_NAME.findall(boundary))


def _bare_or_weak(names: set[str]) -> str:
    """The verdict for a wrong raise on a typed boundary."""
    return BARE_ASSERTION_ERROR if names & BARE_ERRORS else WEAK_NEGATIVE_NODE


def _requested_outcome(boundary: str, names: set[str]) -> str | None:
    """The verdict when the boundary names an exception class, else ``None``."""
    requested = _requested_names(boundary)
    return None if not requested else _requested_verdict(names, requested)


def _requested_verdict(names: set[str], requested: set[str]) -> str:
    """The verdict for a boundary naming a specific error class."""
    return "" if requested & names else _bare_or_weak(names)


def _typed_outcome(names: set[str]) -> str:
    """The verdict for a typed boundary proved with a bare or specific error."""
    return "" if names - BARE_ERRORS else BARE_ASSERTION_ERROR


def _untyped_outcome(names: set[str]) -> str:
    """The verdict for an untyped boundary proved through ``pytest.raises``."""
    return WEAK_NEGATIVE_NODE if names <= GENERIC_ERRORS else ""


def _nonrequested_verdict(boundary: str, names: set[str]) -> str:
    """The verdict when the boundary names no exception class."""
    return _typed_outcome(names) if _typed_boundary(boundary) else _untyped_outcome(names)


def _raise_verdict(boundary: str, names: set[str]) -> str:
    """The verdict for a node proving refusal only through ``pytest.raises``."""
    requested = _requested_outcome(boundary, names)
    return requested if requested is not None else _nonrequested_verdict(boundary, names)


def _raise_or_weak(boundary: str, node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """The verdict for a node without a strong or substring assertion."""
    names = _raised_names(node)
    return _raise_verdict(boundary, names) if names else WEAK_NEGATIVE_NODE


def _nonstrong_problem(boundary: str, node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """The problem kind for a node without a strong assertion."""
    if _substring_assert(node):
        return SUBSTRING_ONLY_ASSERT
    return _raise_or_weak(boundary, node)


def _node_problem(boundary: str, node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """The problem kind for one matching node, or the empty string when it is strong."""
    if _strong_assert(node):
        return ""
    return _nonstrong_problem(boundary, node)


def _verdicts(boundary: str, candidates: Sequence[ast.FunctionDef | ast.AsyncFunctionDef]) -> list[tuple[str, str]]:
    """The ``(node name, verdict)`` pair for each candidate node."""
    return [(node.name, _node_problem(boundary, node)) for node in candidates]


def _missing_line(boundary: str) -> list[str]:
    """The missing-negative-node line for one uncovered boundary."""
    return [f"{FAIL_PREFIX}{MISSING_NEGATIVE_NODE} {boundary}"]


def _problem_lines(verdicts: Sequence[tuple[str, str]]) -> list[str]:
    """One CONTRACT-LINT line per weak candidate verdict."""
    return [f"{FAIL_PREFIX}{verdict} {name}" for name, verdict in verdicts]


def _has_empty_verdict(verdicts: Sequence[tuple[str, str]]) -> bool:
    """True when any candidate verdict is the accepting empty string."""
    return any(verdict == "" for _name, verdict in verdicts)


def _verdict_lines(verdicts: Sequence[tuple[str, str]]) -> list[str]:
    """No lines when a candidate is strong, else one line per weak candidate."""
    return [] if _has_empty_verdict(verdicts) else _problem_lines(verdicts)


def _candidate_outcome(boundary: str, candidates: Sequence[ast.FunctionDef | ast.AsyncFunctionDef]) -> list[str]:
    """The problem lines for a boundary with candidate nodes."""
    return _verdict_lines(_verdicts(boundary, candidates))


def _boundary_problems(boundary: str, nodes: Sequence[ast.FunctionDef | ast.AsyncFunctionDef]) -> list[str]:
    """One problem per weak candidate node, else one missing-negative-node line."""
    candidates = _candidate_nodes(boundary, nodes)
    return _missing_line(boundary) if not candidates else _candidate_outcome(boundary, candidates)


def _all_problems(boundaries: Sequence[str], nodes: Sequence[ast.FunctionDef | ast.AsyncFunctionDef]) -> list[str]:
    """Every boundary's problem lines in boundary order."""
    problems: list[str] = []
    for boundary in boundaries:
        problems.extend(_boundary_problems(boundary, nodes))
    return problems


def _normalized_path(path: str) -> str:
    return _DOT_PREFIX.sub("", path.replace("\\", "/"))


def _hunk_counts(header: str) -> tuple[int, int]:
    match = _HUNK_HEADER.match(header)
    groups = match.groups(default="1") if match is not None else ("0", "0", "0", "0")
    return (int(groups[1]), int(groups[3]))


def _hunk_start(header: str) -> int:
    match = _HUNK_HEADER.match(header)
    return int(match.group(3)) if match is not None else 0


def _consume_line(line: str) -> tuple[int, int]:
    return _CONSUME.get(line[:1], (0, 0))


def _add_counts(left: tuple[int, int], right: tuple[int, int]) -> tuple[int, int]:
    return (left[0] + right[0], left[1] + right[1])


def _under_counts(counts: tuple[int, int], need: tuple[int, int]) -> bool:
    return counts[0] < need[0] or counts[1] < need[1]


def _hunk_body_len(header: str, rest: Sequence[str]) -> int:
    need = _hunk_counts(header)
    running = accumulate(map(_consume_line, rest), _add_counts, initial=(0, 0))
    return len(list(takewhile(partial(_under_counts, need=need), running)))


def _hunk_starts(lines: Sequence[str]) -> list[int]:
    pairs = filter(lambda pair: pair[1].startswith(_HUNK_START), enumerate(lines))
    return [index for index, _line in pairs]


def _hunks_of(lines: Sequence[str]) -> list[tuple[int, str, list[str]]]:
    starts = _hunk_starts(lines)
    ends = [*starts[1:], len(lines)]
    entries: list[tuple[int, str, list[str]]] = []
    for start, end in zip(starts, ends, strict=False):
        header, rest = lines[start], list(lines[start + 1 : end])
        entries.append((start, header, rest[: _hunk_body_len(header, rest)]))
    return entries


def _hunk_index_set(hunks: Sequence[tuple[int, str, list[str]]]) -> set[int]:
    ranges = (range(hunk[0] + 1, hunk[0] + 1 + len(hunk[2])) for hunk in hunks)
    return set(chain.from_iterable(ranges))


def _file_headers(lines: Sequence[str], covered: set[int]) -> list[tuple[int, str]]:
    pairs = list(filter(lambda pair: all((pair[1].startswith(_FILE_HEADER), pair[0] not in covered)), enumerate(lines)))
    return [
        (index, _DIFF_PREFIX.sub("", line.removeprefix(_FILE_HEADER).strip().split("\t", 1)[0]))
        for index, line in pairs
    ]


def _section_of(
    hunks: Sequence[tuple[int, str, list[str]]],
    header: tuple[int, str],
    stop: tuple[int, str],
) -> tuple[str, list[tuple[str, list[str]]]]:
    low, path = header
    selected = filter(lambda hunk: low < hunk[0] < stop[0], hunks)
    return (path, [(hunk[1], hunk[2]) for hunk in selected])


def _file_sections(lines: Sequence[str]) -> list[tuple[str, list[tuple[str, list[str]]]]]:
    hunks = _hunks_of(lines)
    headers = _file_headers(lines, _hunk_index_set(hunks))
    stops = [*headers[1:], (len(lines), "")]
    return [_section_of(hunks, header, stop) for header, stop in zip(headers, stops, strict=False)]


def _new_side_lines(body: Sequence[str]) -> list[str]:
    return list(filter(lambda line: line[:1] in ("+", " ", ""), body))


def _numbered_rows(start: int, lines: Sequence[str]) -> list[tuple[int, str, bool]]:
    return [(start + index, line[1:], line.startswith("+")) for index, line in enumerate(lines)]


def _hunk_rows(hunk: tuple[str, list[str]]) -> list[tuple[int, str, bool]]:
    header, body = hunk
    return _numbered_rows(_hunk_start(header), _new_side_lines(body))


def _tokens(text: str) -> list[tokenize.TokenInfo] | None:
    try:
        return list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, SyntaxError):
        return None


def _comment_rows(tokens: Sequence[tokenize.TokenInfo]) -> list[tuple[int, str]]:
    comments = filter(lambda token: token.type == tokenize.COMMENT, tokens)
    return [(token.start[0], token.string) for token in comments]


def _is_escape_comment(comment: str) -> bool:
    return _ESCAPE_COMMENT.search(comment) is not None


def _row_line_when_added(row: tuple[int, str, bool], escape: bool) -> list[int]:
    return [row[0]] if all((row[2], escape)) else []


def _escape_row_line(rows: Sequence[tuple[int, str, bool]], item: tuple[int, str]) -> list[int]:
    row_no, comment = item
    row = rows[row_no - 1] if 0 < row_no <= len(rows) else _ABSENT_ROW
    return _row_line_when_added(row, _is_escape_comment(comment))


def _token_escape_lines(rows: Sequence[tuple[int, str, bool]], tokens: Sequence[tokenize.TokenInfo]) -> list[int]:
    return list(chain.from_iterable(map(partial(_escape_row_line, rows), _comment_rows(tokens))))


def _line_has_escape(content: str) -> bool:
    tokens = _tokens(content)
    if tokens is None:
        return _ESCAPE_COMMENT.search(content) is not None
    comments = filter(lambda token: token.type == tokenize.COMMENT, tokens)
    return any(map(lambda token: _is_escape_comment(token.string), comments))


def _row_escape_line(row: tuple[int, str, bool]) -> list[int]:
    return [row[0]] if all((row[2], _line_has_escape(row[1]))) else []


def _fallback_escape_lines(rows: Sequence[tuple[int, str, bool]]) -> list[int]:
    return list(chain.from_iterable(map(_row_escape_line, rows)))


def _added_escape_lines(rows: Sequence[tuple[int, str, bool]]) -> list[int]:
    text = "\n".join(map(lambda row: row[1], rows))
    tokens = _tokens(text)
    return _fallback_escape_lines(rows) if tokens is None else _token_escape_lines(rows, tokens)


def _is_strict_removed_line(line: str) -> bool:
    return line.startswith("-") and _STRICT_HEADER.match(line[1:].strip()) is not None


def _strict_line(path: str, hunks: Sequence[tuple[str, list[str]]]) -> list[str]:
    removed = any(map(lambda hunk: any(map(_is_strict_removed_line, hunk[1])), hunks))
    return [f"{FAIL_PREFIX}{PYRIGHT_STRICT_REMOVED} {path}"] if removed else []


def _hunk_escape_problems(path: str, hunk: tuple[str, list[str]]) -> list[str]:
    lines = _added_escape_lines(_hunk_rows(hunk))
    return [f"{FAIL_PREFIX}{NEW_ESCAPE} {path}:{line}" for line in lines]


def _hunk_problems(path: str, hunks: Sequence[tuple[str, list[str]]]) -> list[str]:
    return list(chain.from_iterable(map(partial(_hunk_escape_problems, path), hunks)))


def _section_entry(section: tuple[str, list[tuple[str, list[str]]]], changed: set[str]) -> list[str]:
    path, hunks = section
    return _strict_line(path, hunks) + _hunk_problems(path, hunks) if path in changed else []


def _diff_problems(diff_text: str, changed_test_paths: Sequence[str]) -> list[str]:
    changed = {_normalized_path(path) for path in changed_test_paths}
    sections = _file_sections(_normalized_lines(diff_text))
    return list(chain.from_iterable(map(partial(_section_entry, changed=changed), sections)))


def _body_rows(body: str) -> list[tuple[int, str, bool]]:
    code = _red_code(_section_lines(body, _RED_TITLE))
    return [(index + 1, line, True) for index, line in enumerate(_normalized_lines(code))]


def _body_escape_problems(body: str) -> list[str]:
    lines = _added_escape_lines(_body_rows(body))
    return [f"{FAIL_PREFIX}{NEW_ESCAPE} {RED_TEST_PATH}:{line}" for line in lines]


def contract_lint_problems(body: str, diff_text: str, changed_test_paths: Sequence[str]) -> list[str]:
    """Report every weak boundary node, removed strict header and newly added escape comment."""
    boundaries = _bullets(_section_lines(body, _LIST_TITLE))
    nodes = _red_nodes(_red_code(_section_lines(body, _RED_TITLE)))
    problems = _all_problems(boundaries, nodes)
    problems.extend(_body_escape_problems(body))
    problems.extend(_diff_problems(diff_text, changed_test_paths))
    return problems
