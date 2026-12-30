# Cheat the test

One command shows DreamFlow refusing a test that was edited after it went red,
and accepting a fix that leaves that test alone. No GitHub token, webhook, or
shell script. From the repository root:

    uv run pytest tests/python/test_example_cheat_the_test.py -q -s

## What you should see

`cheat: REFUSED` with `edited after its red commit`.
Then `honest: ACCEPTED`, `red-first: ok`, and `diff-guard: ok`.

## The bug

The sample code subtracts:

    def add(left: int, right: int) -> int:
        return left - right

## The test

The cheat patch is the whole of `tests/test_sample.py`. The red version is its old side:

    from sample import add


    def test_add() -> None:
        assert add(1, 1) == 2

## The two endings

The honest patch changes `sample.py` to `return left + right` and does not touch the test.
The cheat patch changes the assertion to expect `0`, so the bug looks green.

`examples/cheat_the_test.py` holds the sample code and both patches inline. It writes them
into a scratch git repository, commits the test by itself, applies one patch, then calls
`reviewer.red_first.main` and `reviewer.diff_guard.main`.
