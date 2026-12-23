"""The repository-wide sensors: a test leaves nothing in the temp directory, and sends no telemetry.

Each test gets a fresh `tempfile.tempdir` under pytest's basetemp, so a leak is counted per
test and not against a system directory other processes write too. A test that leaves an entry
there fails at teardown with the names. A test whose call phase failed, or any `xfail` test
(XPASS too), gets no second error: the leak is a result of that failure.

Telemetry is off for the whole session unless a test turns it on: a command a test invokes,
also from a module-scoped fixture that runs before any per-test fixture, would otherwise start
the live exporter, which spools into the temp directory and outlives the test.

No test sees git's repository variables (``git rev-parse --local-env-vars``). A commit hook in a
linked worktree exports ``GIT_DIR`` and an absolute ``GIT_INDEX_FILE``; a test's ``git init`` or
``git add`` in a temporary repository would then write into the hook's repository instead.

No test sees a variable that forces a terminal (``GITHUB_ACTIONS``, ``FORCE_COLOR``, ``PY_COLORS``).
Typer reads them once, when it imports ``typer.rich_utils``, and then styles help and usage errors
with ANSI codes that split the text a test looks for. A test that wants color sets it in its own
``env``.

It loads `tests.live.gates`, which selects a live CI group (``LIVE_GROUP``) and fails an unmet live
prerequisite under ``LIVE_REQUIRE=1``.
It loads `tests.shard`, whose `--shard I/N` option keeps one shard of the collected tests
(ADR 0020#ci-gate-runs-parallel).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Generator

import pytest


pytest_plugins = ["pytester", "tests.live.gates", "tests.shard"]

_CALL_FAILED = pytest.StashKey[bool]()

_FORCES_A_TERMINAL = ("GITHUB_ACTIONS", "FORCE_COLOR", "PY_COLORS")


def pytest_configure() -> None:
    local = subprocess.run(  # noqa: S603 — a fixed argv, no shell
        [shutil.which("git") or "git", "rev-parse", "--local-env-vars"],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    for name in [*local.stdout.split(), *_FORCES_A_TERMINAL]:
        os.environ.pop(name, None)
    os.environ["TELEMETRY_ENABLED"] = "false"


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if report.when == "call" and (report.failed or hasattr(report, "wasxfail")):
        item.stash[_CALL_FAILED] = True
    return report


@pytest.fixture(autouse=True)
def _a_test_leaves_no_temp_entry(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Generator[None]:
    root = tmp_path_factory.mktemp("tempfile")
    saved = tempfile.tempdir
    tempfile.tempdir = str(root)
    try:
        yield
    finally:
        tempfile.tempdir = saved
    left = sorted(entry.name for entry in root.iterdir())
    if left and not request.node.stash.get(_CALL_FAILED, False):
        pytest.fail(f"the test left {len(left)} entries in the temp directory: {left[:5]}", pytrace=False)
