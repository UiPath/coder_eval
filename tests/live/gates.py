"""Which live CI group a live test is in, and what a CI job requires of it.

`live.yml` runs one job per group (ADR 0020#live-jobs-run-per-group). ``LIVE_GROUP`` keeps the
live tests of one group. ``LIVE_REQUIRE=1`` turns a missing prerequisite into a failure, and
fails a session that passed no test (ADR 0020#live-require-fails-unmet). The root
``conftest.py`` registers this module as a plugin, so it imports nothing heavy.
"""

from __future__ import annotations

import os
from typing import NoReturn

import pytest

from tests.live.models import LIVE_MODELS


GROUP_VARIABLE = "LIVE_GROUP"
REQUIRE_VARIABLE = "LIVE_REQUIRE"
SHARED = "shared"
"""The group of a live test that is no one kind's: the judges, the user corpus, BYOA."""
HARBOR = "harbor"
"""The Harbor round trips. `harbor-e2e.yml` runs them; no `live.yml` job selects them."""
GROUPS: tuple[str, ...] = (*sorted(LIVE_MODELS), SHARED, HARBOR)


def live_group(item: pytest.Item) -> str | None:
    """The group of a live test, or ``None`` for a test without the ``live`` marker.

    A ``kind`` parameter wins, then the module's ``LIVE_KIND``, then its ``LIVE_GROUP``. Any
    other live test is `SHARED`.
    """
    if item.get_closest_marker("live") is None:
        return None
    callspec = getattr(item, "callspec", None)
    kind = callspec.params.get("kind") if callspec is not None else None
    if isinstance(kind, str):
        return kind
    module = getattr(item, "module", None)
    return getattr(module, "LIVE_KIND", None) or getattr(module, "LIVE_GROUP", SHARED)


def skip_unmet(reason: str) -> NoReturn:
    """Skip for a prerequisite that this host does not have; under ``LIVE_REQUIRE=1``, fail.

    A docker image of the wrong architecture is such a prerequisite. A skip by design (a docker-only
    case on the local driver) calls `pytest.skip` and stays a skip.
    """
    __tracebackhide__ = True
    if os.environ.get(REQUIRE_VARIABLE) == "1":
        pytest.fail(f"{REQUIRE_VARIABLE}=1 and {reason}")
    pytest.skip(reason)


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    wanted = os.environ.get(GROUP_VARIABLE) or None
    if wanted is not None and wanted not in GROUPS:
        raise pytest.UsageError(f"{GROUP_VARIABLE}={wanted} names no group; the groups are {', '.join(GROUPS)}")
    grouped = [(item, live_group(item)) for item in items]
    unknown = sorted(item.nodeid for item, group in grouped if group is not None and group not in GROUPS)
    if unknown:
        raise pytest.UsageError(f"these live tests are in no group of {', '.join(GROUPS)}: {', '.join(unknown)}")
    if wanted is None:
        return
    deselected = [item for item, group in grouped if group not in (None, wanted)]
    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = [item for item, group in grouped if group in (None, wanted)]


class _PassFloor:
    """Under ``LIVE_REQUIRE=1``: a session that passed no test fails."""

    def __init__(self) -> None:
        self.passed = 0

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.when == "call" and report.passed:
            self.passed += 1

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        if self.passed == 0 and session.exitstatus == pytest.ExitCode.OK:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
            reporter = session.config.pluginmanager.get_plugin("terminalreporter")
            if reporter is not None:
                reporter.write_line(f"{REQUIRE_VARIABLE}=1 and no test passed")


def pytest_configure(config: pytest.Config) -> None:
    if os.environ.get(REQUIRE_VARIABLE) == "1":
        config.pluginmanager.register(_PassFloor(), "live-pass-floor")
