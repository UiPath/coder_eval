"""Every env unit test leaves `UNREMOVED` as it found it.

A name left in it makes the exit net run a real `docker rm -f` from the test process.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from coder_eval.env.docker_owner import UNREMOVED


@pytest.fixture(autouse=True)
def _unremoved_restored() -> Iterator[None]:
    """`UNREMOVED` as it was before the test."""
    saved = set(UNREMOVED)
    try:
        yield
    finally:
        UNREMOVED.clear()
        UNREMOVED.update(saved)
