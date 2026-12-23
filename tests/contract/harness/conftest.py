"""Fixtures the contract gates share with the runner's own suites: one environment, one fake."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from coder_eval.env.local import LocalEnvironment
from tests.unit.harness.conftest import local_environment, non_root_host  # noqa: F401 — the autouse fixture applies here too


@pytest.fixture
async def env(tmp_path: Path) -> AsyncIterator[LocalEnvironment]:
    """A started local environment over ``tmp_path`` that leaves no child behind."""
    environment = local_environment(tmp_path, task_id="contract/harness")
    await environment.start()
    try:
        yield environment
        assert (await environment.sweep()).count == 0, "the gate left a child process behind"
    finally:
        await environment.stop()
