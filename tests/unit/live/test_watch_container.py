"""What a watch of the container's processes makes of a listing that failed while the turn ran."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import pytest

from coder_eval.env.protocol import CommandResult, Environment
from tests.live.harness import cli_live


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_live, "WATCH_INTERVAL_SECONDS", 0.0)


def _listing(exit_code: int | None, stdout: str = "", error: str | None = None) -> CommandResult:
    return CommandResult(command="ps", exit_code=exit_code, stdout=stdout, stderr="", error=error)


async def _watch(*listings: CommandResult) -> dict[str, set[str]]:
    """Watch a turn that ends with the last of ``listings``."""
    ended = asyncio.Event()
    left = list(listings)

    async def ps(*_: object, **__: object) -> CommandResult:
        listing = left.pop(0)
        if not left:
            ended.set()
        return listing

    turn: asyncio.Task[Any] = asyncio.create_task(ended.wait())  # type: ignore[arg-type]
    try:
        return await cli_live.watch_container(cast(Environment, SimpleNamespace(exec=ps)), turn, "app-server")
    finally:
        turn.cancel()


@pytest.mark.parametrize(
    ("failed", "why"),
    [
        (_listing(137), "exit 137"),
        (_listing(128), "exit 128"),
        (_listing(None, error="timed out after 30s"), "timed out after 30s"),
    ],
)
async def test_a_failed_listing_is_logged_and_is_no_sample(
    failed: CommandResult, why: str, caplog: pytest.LogCaptureFixture
) -> None:
    seen = await _watch(_listing(0, "codex app-server\nsleep 240\n"), failed)
    assert seen == {"app-server": {"codex app-server"}}
    assert why in caplog.text


async def test_a_watch_whose_every_listing_failed_saw_nothing() -> None:
    assert await _watch(_listing(137), _listing(137)) == {"app-server": set()}


async def test_a_failed_listing_after_the_turn_fails_the_case() -> None:
    async def ps(*_: object, **__: object) -> CommandResult:
        return _listing(137)

    with pytest.raises(AssertionError, match="nothing is proved: exit 137"):
        await cli_live.container_args(cast(Environment, SimpleNamespace(exec=ps)))
