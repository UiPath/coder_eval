"""Pytest configuration for the unit suite. Fixtures arrive with the modules they serve.

It also holds the reach accounting for ``tests/unit/kernel/test_reducer_property.py``. That
module's corpus may legitimately refuse a case, so every per-case assertion is satisfied by a
reducer that refuses EVERY case — the floors below are what notice.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path

import pytest

from coder_eval.cli.console import own_loggers
from coder_eval.grading.registry import load_criteria
from coder_eval.harness.registry import load_harnesses
from coder_eval.kernel.retry import RetryDecision, decide_retry
from coder_eval.schema.records.common import AgentErrorCategory


pytest_plugins: list[str] = []


@pytest.fixture(autouse=True, scope="session")
def _harnesses() -> None:
    """Install the kinds and the criterion types once per session, the way the CLI root callback does.

    Nothing under `schema` loads them itself, so a suite that builds a task with an
    ``agent:`` block or a plugin's criterion needs this the way a command needs the callback.
    """
    load_harnesses()
    load_criteria()


@functools.cache
def _own_logger_names() -> tuple[str, ...]:
    """`own_loggers` reads the entry-point metadata; once per session is enough for the restore."""
    return own_loggers()


@pytest.fixture(autouse=True)
def _restore_root_logging() -> Iterator[None]:
    """`configure_logging` sets the levels of the root and own loggers and the root's handlers; put
    them back after each case."""
    with root_logging_restored():
        yield


@contextlib.contextmanager
def root_logging_restored() -> Iterator[None]:
    """The root and own loggers' levels and the root's handlers, put back on exit; a module-scoped
    fixture that runs a command uses it, because the per-case restore does not cover it."""
    root = logging.getLogger()
    level, handlers = root.level, list(root.handlers)
    own = {name: logging.getLogger(name).level for name in _own_logger_names()}
    try:
        yield
    finally:
        for handler in [handler for handler in root.handlers if handler not in handlers]:
            root.removeHandler(handler)
            handler.close()
        root.setLevel(level)
        for name, own_level in own.items():
            logging.getLogger(name).setLevel(own_level)


@pytest.fixture
def fake_dir(tmp_path: Path) -> Path:
    """Where the generated fake CLI and its audit live, first on the runner's `path_prepend`."""
    directory = tmp_path / "fake-bin"
    directory.mkdir()
    return directory


@pytest.fixture
def reject_verifier_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    """A direct verifier call must fail if it tries to skip a check."""
    monkeypatch.setattr(pytest, "skip", pytest.fail)


@pytest.fixture
def slept(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Every delay a retry loop waited, with the wait itself made instant."""
    waited: list[float] = []
    real: Callable[[float], Awaitable[None]] = asyncio.sleep

    async def scripted(delay: float, *args: object, **kwargs: object) -> None:
        waited.append(delay)
        await real(0)

    monkeypatch.setattr(asyncio, "sleep", scripted)
    return waited


@pytest.fixture
def instant_backoff(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Keep the retry table's own decisions and make the wait each one asks for instant.

    The table's delays are seconds long on purpose (`kernel/retry.py` pins the arithmetic), so a
    suite that drives the loop for its LINES rather than for its clock collects them here instead
    of sleeping them. Patching `asyncio.sleep` would also fire every deadline at once.
    """
    waited: list[float] = []

    def scripted(
        kind: AgentErrorCategory,
        *,
        tool_calls: int,
        retries_made: int,
        jitter_fraction: float,
        cap: int | None = None,
    ) -> RetryDecision:
        decision = decide_retry(
            kind, tool_calls=tool_calls, retries_made=retries_made, jitter_fraction=jitter_fraction, cap=cap
        )
        if decision.delay_s is None:
            return decision
        waited.append(decision.delay_s)
        return dataclasses.replace(decision, delay_s=0.0)

    monkeypatch.setattr("coder_eval.harness.runner.decide_retry", scripted)
    return waited


REACH_CASE = "tests/unit/kernel/test_reducer_property.py::test_a_random_script_either_refuses_or_closes"
"""The parametrised case whose runs are tallied — that one node id, matched exactly once its
parameters are stripped, so a test added beside it does not shift the total. Counted from the node
id, so the tally does not ride the same mechanism as the arms below: a gate that can only fail
open is not a gate."""

REACH_PROPERTY = "reducer_property_reach"
"""The arm name each property case records. A case records ``refused``, or ``closed`` plus every
further arm it reached, so the arms NEST rather than partition."""

REACH_TOTAL = 1200
"""The full parametrisation (200 seeds x 2 bases x 3 granularities), which
``test_reducer_property`` asserts against its own parameters. A filtered run floors nothing."""

REACH_FLOORS: dict[str, int] = {"closed": 600, "closed-tokens": 560, "closed-measured": 80, "closed-first-output": 120}
"""Measured over the 1200 cases: 750 close, 708 of those compare at least one token
bucket, 102 close a fully measured turn, 151 have a step with a first-output latency. Each floor sits ~20%
under its own measurement.

Nested, not disjoint: a floor on "closed but unmeasured" would go RED when a generator change made
more cases fully measured, which is an improvement."""

_reach: Counter[str] = Counter()
_cases = Counter[str]()


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """Tally the corpus in the controller, where xdist delivers every worker's report.

    The Makefile runs xdist workers, so a module-level counter never aggregates and this hook plus
    ``pytest_sessionfinish`` are the pair that survives. This file is an INITIAL conftest; a hook
    in ``tests/unit/kernel/conftest.py`` is never loaded by the controller under ``pytest tests/``
    and would gate nothing.
    """
    if report.when != "call":
        return
    # Exact, not a prefix: a test named `…_closes_and_more` would silently shift the total and
    # take the floors with it.
    if report.nodeid.partition("[")[0] == REACH_CASE:
        _cases["ran"] += 1
    for name, value in report.user_properties:
        if name == REACH_PROPERTY:
            _reach[str(value)] += 1


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Fail an otherwise green run whose property corpus stopped reaching its assertions."""
    if hasattr(session.config, "workerinput") or exitstatus != 0:
        return
    if _cases["ran"] != REACH_TOTAL:
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    recorded = _reach["refused"] + _reach["closed"]
    if recorded != _cases["ran"]:
        _fail(session, reporter, f"the reach accounting recorded {recorded} of {_cases['ran']} cases")
        return
    short = {name: _reach[name] for name, floor in REACH_FLOORS.items() if _reach[name] < floor}
    if short:
        below = ", ".join(f"{name} {count} < {REACH_FLOORS[name]}" for name, count in sorted(short.items()))
        _fail(session, reporter, f"the reducer property corpus is below its reach floor: {below}")


def _fail(session: pytest.Session, reporter: pytest.TerminalReporter | None, headline: str) -> None:
    session.exitstatus = pytest.ExitCode.TESTS_FAILED
    if reporter is None:
        return
    counts = ", ".join(f"{name}={count}" for name, count in sorted(_reach.items()))
    reporter.write_line(headline, red=True)
    reporter.write_line(f"  per-arm counts: {counts}")
    reporter.write_line(
        "  Every case still passes. That is the point: the corpus no longer drives the fold far "
        + "enough for passing to mean anything. Re-measure before moving a floor."
    )
