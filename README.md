# dreamflow-beta

**Early preview.** The dreamflow-beta repository is a small copy of three DreamFlow checks and one demo. It is not the full DreamFlow system.

DreamFlow is a test-first workflow for changes written with coding agents. The idea is simple: a model's report that something is done is not proof. A new test should fail first, stay unchanged, and the change should stay small enough to review.

## What this preview contains

This repository contains three checks taken from DreamFlow:

- **Red-first** (`reviewer/red_first.py`) checks that a new test was committed while it was failing, and that the test was not edited afterwards.
- **Diff guard** (`reviewer/diff_guard.py`) checks that a change does not edit an existing test or other protected paths.
- **File cap** (`reviewer/file_cap.py`) checks how many files a change touches, and whether a new module has a caller. A local run also applies DreamFlow's rule that a code change includes a row-named wiring test.

The demo (`examples/cheat_the_test.py`) builds a tiny scratch git repository. It shows red-first refusing a test that was edited after it failed, and accepting an honest code fix. The demo calls the real red-first and diff-guard checks. See the [demo description](examples/cheat-the-test/README.md) and the [architecture note](docs/ARCHITECTURE.md) for more detail.

## Quickstart

You need [uv](https://docs.astral.sh/uv/) and git. uv uses Python 3.12 and downloads it if it is not already installed. You do not need a GitHub token or a model key. Clone the repository and run the demo from its folder:

```
git clone https://github.com/DreamStead/dreamflow-beta.git
cd dreamflow-beta
uv sync --python 3.12
uv run pytest tests/python/test_example_cheat_the_test.py -q -s
```

Expected demo output includes:

```
cheat: REFUSED
red-first: FAIL tests/test_sample.py: edited after its red commit
honest: ACCEPTED
red-first: ok
diff-guard: ok
```

Run the tests included in this preview:

```
uv run pytest tests/python -q
```

To run a check yourself, stay in the dreamflow-beta folder. The repository you check must be a git repository with a base commit and a later commit, and it must contain this preview's pyproject.toml, including the [tool.red_first] table. A repository without that configuration can fail with a missing-file or missing-setting error.

```
uv run python -m reviewer.red_first --base BASE --head HEAD --repo PATH
uv run python -m reviewer.diff_guard --base BASE --head HEAD --repo PATH --timeout-s 120
uv run python -m reviewer.file_cap --base BASE --head HEAD --repo PATH --timeout-s 120
```

Replace `BASE`, `HEAD`, and `PATH` with the base commit, the commit to check, and the path to the repository you want to check. The checks run the target repository's tests in this preview's environment, so install any dependencies those tests need into this environment first. Only check repositories you trust. A file-cap check on a code change also expects a wiring test named `tests/python/test_<name>_wiring.py` that calls the code through a live entry.

## Early preview: what works and what does not

**Works in this preview**

- The demo runs locally and shows red-first refusing an edited test.
- The three checks can be run as commands against a git repository.
- The included tests cover the demo and the core logic of the three checks.

**Not included, or not shown to work here**

- The full path from a GitHub issue to a pull request is not included. In the working system, launching the building and reviewing agents depends on separate private tools.
- This preview does not start coding agents, open pull requests, or merge anything.
- Tests pass on Windows and Linux. macOS has not been tested for this copy.
- A local file-cap run also checks for a row-named wiring test. A small change can fail that rule even when it stays under the file cap.
- This is an early beta. Do not treat it as a finished product.

## Authorship

This preview was assembled with AI coding tools, under a human owner who decides what is published.

## License

MIT. See [LICENSE](LICENSE). Copyright (c) 2026 Steven Luke Thompson (DreamStead).

## Feedback

Outside code contributions are not accepted yet. Feedback is welcome through [GitHub issues](https://github.com/DreamStead/dreamflow-beta/issues/new/choose). See [CONTRIBUTING.md](CONTRIBUTING.md). Report suspected vulnerabilities through [private vulnerability reporting](https://github.com/DreamStead/dreamflow-beta/security/advisories/new), as described in [SECURITY.md](SECURITY.md).
