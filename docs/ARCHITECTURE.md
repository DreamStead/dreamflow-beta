# Architecture note

This preview is a slice, not the whole system.

## Pieces

| Piece | Role |
|---|---|
| `reviewer/red_first.py` | Proves a new test failed before the fix, and was not edited later. |
| `reviewer/diff_guard.py` | Refuses edits to existing tests and other protected paths. |
| `reviewer/file_cap.py` | Limits counted files and checks named callers. |
| `examples/cheat_the_test.py` | Runs red-first and diff-guard on a scratch repository. |
| `tests/python/` | Tests for the demo and the three checks. |

The checks share helper modules in `reviewer/`, plus `builder/__init__.py`. Some optional helper modules are not included. `reviewer/git_paths.py` falls back to `reviewer.file_cap` when an optional helper is absent.

`pyproject.toml` in this preview is a slim configuration. It keeps the project metadata, the test settings, and the tables the checks read: `tool.red_first`, `tool.file_cap`, and `tool.gates.diff_guard`. The full source configuration contains private pipeline settings and was not copied.

## What is outside this preview

The working DreamFlow pipeline prepares an issue, launches agents, opens a pull request, and waits for a person to merge. Those steps use private tools that are not in this folder.

## Configuration included in this preview

- `reviewer/gate_contract.json`
- `reviewer/permission_policy.toml` (reference policy; the included checks do not read it)
- `reviewer/critical_path_keep.toml`
- `reviewer/bookkeeping_paths.json`
- `reviewer/red_first_typings.json`
- `pyproject.toml`
