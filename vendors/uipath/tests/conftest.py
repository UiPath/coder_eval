"""The one fixture the vendor suites share: a started local environment over ``tmp_path``."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from coder_eval.spi import Environment
from coder_eval.testing.conformance import conformance_environment


@pytest.fixture
async def env(tmp_path: Path) -> AsyncIterator[Environment]:
    async with conformance_environment(tmp_path) as environment:
        yield environment
