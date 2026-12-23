"""`Harness.prepare_decoding` gets the replicate's `Requested` before the first line
(ADR 0003#decoder-learns-requested-before-lines). The replay side is pinned by the grok decoder
tests, whose output changes with the requested model."""

from __future__ import annotations

from pathlib import Path

from coder_eval.env.local import LocalEnvironment
from coder_eval.schema.records.extension import Requested
from coder_eval.schema.records.stream import HarnessLine, RunnerLine
from tests.unit.harness.conftest import runner_for
from tests.unit.harness.fake_harness import FakeHarness


class _Preparing(FakeHarness):
    def __init__(self) -> None:
        super().__init__()
        self.prepared: list[Requested] = []

    def prepare_decoding(self, requested: Requested) -> None:
        self.prepared.append(requested)


async def test_the_runner_hands_the_requested_model_to_the_harness_when_it_opens(
    env: LocalEnvironment, fake_dir: Path
) -> None:
    harness = _Preparing()
    lines: list[HarnessLine | RunnerLine] = []
    runner = runner_for(harness, env, fake_dir, lines=lines)
    assert harness.prepared == []
    await runner.open()
    assert [requested.model for requested in harness.prepared] == ["fake/model"]
