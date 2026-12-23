"""What every kill path shares: the signal a reap reads off the exit code, and the counted sweep."""

from __future__ import annotations

import logging
import os
from types import SimpleNamespace
from typing import cast

import pytest

from coder_eval.env import host
from coder_eval.env.protocol import EnvError, Environment, SweepReport
from coder_eval.harness.kill import kill_path_sweep, reap_signal


def _env_sweeping(result: SweepReport | Exception) -> Environment:
    async def sweep() -> SweepReport:
        if isinstance(result, Exception):
            raise result
        return result

    return cast(Environment, SimpleNamespace(sweep=sweep))


class TestReapSignal:
    @pytest.mark.parametrize(
        ("exit_code", "expected"),
        [
            pytest.param(
                -9,
                "SIGKILL",
                marks=pytest.mark.skipif(os.name == "nt", reason="the local SIGKILL exists on a POSIX host only"),
            ),
            (137, "SIGKILL"),
            (-2, "SIGINT"),
            (130, "SIGINT"),
            (0, "SIGINT"),
            (None, "SIGINT"),
        ],
    )
    def test_the_signal_is_read_from_the_code_the_reap_collected(self, exit_code: int | None, expected: str) -> None:
        """``137`` is what a ``docker exec`` client reports for a SIGKILLed inner pid (arch#turn-runner)."""
        assert reap_signal(exit_code) == expected

    @pytest.mark.parametrize(
        ("exit_code", "expected"), [(137, "SIGKILL"), (-9, "SIGINT"), (1, "SIGINT"), (None, "SIGINT")]
    )
    def test_on_windows_only_the_container_code_is_a_kill(
        self, monkeypatch: pytest.MonkeyPatch, exit_code: int | None, expected: str
    ) -> None:
        """A Windows child ended by ``TerminateProcess`` reports an exit code, never a signal."""
        monkeypatch.setattr(host, "POSIX", False)
        assert reap_signal(exit_code) == expected


class TestKillPathSweep:
    async def test_it_counts_what_the_sweep_killed(self) -> None:
        assert await kill_path_sweep(_env_sweeping(SweepReport(pids=(11, 12)))) == 2

    async def test_a_sweep_that_found_nothing_counts_zero(self) -> None:
        assert await kill_path_sweep(_env_sweeping(SweepReport())) == 0

    async def test_a_sweep_that_fails_is_logged_and_counts_zero(self, caplog: pytest.LogCaptureFixture) -> None:
        failure = EnvError("could not sweep the container: No such container")
        with caplog.at_level(logging.ERROR, logger="coder_eval.harness.kill"):
            assert await kill_path_sweep(_env_sweeping(failure)) == 0
        assert [record.message for record in caplog.records] == [
            "the sweep failed on the kill path; the turn still finalizes"
        ]
