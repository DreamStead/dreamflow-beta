"""Suite-wide test seams (subprocess guard + live env/network isolation).

Every test runs inside pytest-subprocess ``fake_process``. Unregistered commands still run for real,
except:

* ``gh`` (any path, any extension) never runs: the call gets exit 127 and the test fails with
  "real gh blocked". Patch the module's fake-gh seam instead of reaching GitHub.
* ``git`` has a per-test call budget (default 200, ``@pytest.mark.git_budget(n)`` to change it).

``@pytest.mark.real_subprocess`` exempts a test from both rules.
"""

from __future__ import annotations

import os
import shlex
import socket
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

DEFAULT_GIT_BUDGET = 200
GUARD_MESSAGE = (
    "real gh blocked: a unit test tried to run `gh` {argv!r}; patch the fake-gh seam "
    "instead"
)
_STATE = pytest.StashKey[dict]()


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "real_subprocess: exempt this test from the gh block and git budget")
    config.addinivalue_line("markers", "git_budget(n): allow at most n git calls in this test (default 200)")
    config.addinivalue_line("markers", "network: allow live outbound non-loopback sockets in this test")
    # Concurrent ruff under xdist must not share a cache.
    # Isolate per worker process; override an inherited CI RUFF_CACHE_DIR.
    # This is not a timeout bump.
    worker = os.environ.get("PYTEST_XDIST_WORKER") or "master"
    path = Path(tempfile.gettempdir()) / f"df-ruff-cache-{worker}-{os.getpid()}"
    path.mkdir(parents=True, exist_ok=True)
    os.environ["RUFF_CACHE_DIR"] = str(path)


def _program(command: object) -> str:
    if isinstance(command, (str, bytes, os.PathLike)):
        text = os.fsdecode(command)
        try:
            parts = shlex.split(text, posix=os.name != "nt")
        except ValueError:
            parts = text.split()
        first = parts[0] if parts else ""
    else:
        try:
            first = os.fsdecode(next(iter(command)))  # type: ignore[call-overload]
        except (StopIteration, TypeError):
            return ""
    name = first.strip("\"'").replace("\\", "/").rsplit("/", 1)[-1].lower()
    for ext in (".exe", ".cmd", ".bat", ".com"):
        if name.endswith(ext):
            return name[: -len(ext)]
    return name


@pytest.fixture(autouse=True)
def _subprocess_guard(request: pytest.FixtureRequest) -> Iterator[None]:
    if request.node.get_closest_marker("real_subprocess") is not None:
        yield
        return
    fake_process = request.getfixturevalue("fake_process")
    fake_process.allow_unregistered(True)
    fake_process.keep_last_process(True)
    blocked: list[object] = []

    def _block(process: object) -> None:
        blocked.append(getattr(process, "args", None))

    fake_process.register(
        [fake_process.program("gh"), fake_process.any()],
        stderr="real gh blocked by tests/python/conftest.py\n",
        returncode=127,
        callback=_block,
    )
    # A pass-through definition so git still runs for real but every call is recorded.
    fake_process.pass_command([fake_process.program("git"), fake_process.any()])
    marker = request.node.get_closest_marker("git_budget")
    budget = int(marker.args[0]) if marker is not None and marker.args else DEFAULT_GIT_BUDGET
    request.node.stash[_STATE] = {"fake": fake_process, "blocked": blocked, "budget": budget}
    yield


def _violation(item: pytest.Item) -> str | None:
    state = item.stash.get(_STATE, None)
    if state is None:
        return None
    calls = list(state["fake"].calls)
    gh = [c for c in calls if _program(c) == "gh"]
    if gh or state["blocked"]:
        return GUARD_MESSAGE.format(argv=gh[0] if gh else state["blocked"][0])
    git = sum(1 for c in calls if _program(c) == "git")
    if git > state["budget"]:
        return f"git call budget {state['budget']} exceeded: this test ran git {git} times"
    return None


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Iterator[None]:
    result = yield
    problem = _violation(item)
    if problem is not None:
        pytest.fail(problem, pytrace=False)
    return result


LIVE_ENV_VARS = (
    "HW_SESSION_END_WEBHOOK_URL",
    "HW_SESSION_END_WEBHOOK_AUTH",
    "DEEPSEEK_API_KEY",
    "GROK_API_KEY",
    "OPENAI_API_KEY",
    "GITHUB_EVENT_PATH",
)
# An outer test runner may export settings into child pytest runs; tests must see a clean default environment.
GATE_ENV_VARS = ("DF_GATE_SLOTS",)
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
NETWORK_BLOCK = "Live network access blocked in tests; inject a stub"


def connect_is_loopback(address: object) -> bool:
    """Unix-domain sockets and loopback TCP/IP are allowed; everything else is not."""
    if isinstance(address, (bytes, str)):
        return True
    if not isinstance(address, tuple) or not address:
        return False
    host = address[0]
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    return str(host) in LOOPBACK_HOSTS


@pytest.fixture(autouse=True)
def _test_seam_isolation(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in (*LIVE_ENV_VARS, *GATE_ENV_VARS):
        monkeypatch.delenv(name, raising=False)
    if request.node.get_closest_marker("network") is not None:
        yield
        return
    original = socket.socket.connect

    def _guarded(self: socket.socket, address: object) -> None:
        if not connect_is_loopback(address):
            raise RuntimeError(NETWORK_BLOCK)
        original(self, address)  # type: ignore[arg-type]

    monkeypatch.setattr(socket.socket, "connect", _guarded)
    yield
