"""Every recorded stream decodes and replays to the golden beside it, and closes both identities.

A golden is ``<kind>/<stream>.expected.json``: each stored line's facts by line number, each
``finish``'s facts, and the replayed trajectory. ``UPDATE_SNAPSHOTS=1`` rewrites them; review the
diff before you commit it. What a golden cannot hold stays in each harness package: the token
buckets a harness must keep reporting, and a dialog replayed with the utterances that opened it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coder_eval.harness.registry import load_harnesses
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.views import trajectory_extension
from coder_eval.testing.goldens import assert_stream_golden


HERE = Path(__file__).parent
STREAMS = sorted(HERE.glob("*/*.jsonl"))
GOLDENS = sorted(HERE.glob("*/*.expected.json"))


@pytest.mark.parametrize("stream", STREAMS, ids=[f"{path.parent.name}/{path.stem}" for path in STREAMS])
def test_a_recorded_stream_replays_to_its_golden(stream: Path) -> None:
    assert_stream_golden(stream, load_harnesses()[stream.parent.name]())


def test_every_golden_has_its_stream() -> None:
    goldens = {path.with_name(path.name.removesuffix(".expected.json")) for path in HERE.glob("*/*.expected.json")}
    assert goldens == {path.with_suffix("") for path in STREAMS}


@pytest.mark.parametrize("golden", GOLDENS, ids=[f"{path.parent.name}/{path.name}" for path in GOLDENS])
def test_a_goldens_final_cost_is_its_extension_cost(golden: Path) -> None:
    """ATIF readers read ``final_metrics``; it must hold the cost the extension records, ``None`` included."""
    trajectory = Trajectory.model_validate(json.loads(golden.read_text(encoding="utf-8"))["trajectory"])
    extension = trajectory_extension(trajectory)
    assert trajectory.final_metrics is not None
    assert extension is not None
    assert trajectory.final_metrics.total_cost_usd == extension.cost.usd
