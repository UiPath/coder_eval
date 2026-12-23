"""Harbor's own ``Trajectory`` model reads the ATIF coder-eval writes, so no emitter is needed.

(a) ``tests/contract/schema/fixtures/atif/known_good_trajectory.json``, the harbor-validated ATIF
fixture, read by path. (b) ``fixtures/vnext_trajectory.json``: the ``trajectory.json`` of a local
``coder-eval run tasks/hello_date.yaml`` on Claude Code (run ``2026-03-05_23-09-54``, two tool
calls), with its macOS temp directory rewritten to ``/tmp/``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


pytest.importorskip("harbor")

from harbor.models.trajectories.trajectory import Trajectory as HarborTrajectory

from coder_eval.reports.harbor.atif_input import read_trajectory
from coder_eval.schema.records.atif import ATIF_SCHEMA_VERSION
from coder_eval.schema.records.extension import SystemStepExtension
from coder_eval.schema.records.steps import COMPACTION_MARKER, CONTEXT_MANAGEMENT_KEY, compaction_step
from coder_eval.spi import Trajectory


HERE = Path(__file__).resolve().parent
KNOWN_GOOD = HERE.parents[2] / "tests" / "contract" / "schema" / "fixtures" / "atif" / "known_good_trajectory.json"
VNEXT = HERE / "fixtures" / "vnext_trajectory.json"


@pytest.mark.parametrize("path", [KNOWN_GOOD, VNEXT], ids=["known-good-atif", "vnext-claude-run"])
def test_harbor_validates_the_trajectory(path: Path) -> None:
    raw = json.loads(path.read_text(encoding="utf-8"))
    HarborTrajectory.model_validate(raw)
    Trajectory.model_validate(raw)


def test_harbor_validates_the_version_we_write() -> None:
    raw = json.loads(KNOWN_GOOD.read_text(encoding="utf-8"))
    del raw["schema_version"]
    written = Trajectory.model_validate(raw).model_dump(mode="json", exclude_none=True)
    assert written["schema_version"] == ATIF_SCHEMA_VERSION
    HarborTrajectory.model_validate(written)


def test_the_vnext_fixture_holds_tool_calls() -> None:
    steps = json.loads(VNEXT.read_text(encoding="utf-8"))["steps"]
    assert sum(len(step.get("tool_calls") or []) for step in steps) >= 1


def test_harbor_validates_a_compaction_step_and_the_ingest_keeps_it_as_written(tmp_path: Path) -> None:
    known = Trajectory.model_validate_json(KNOWN_GOOD.read_bytes())
    user, *agent = known.steps
    steps = [user, agent[0], compaction_step(SystemStepExtension(turn=1), at=None), *agent[1:]]
    renumbered = [step.model_copy(update={"step_id": index}) for index, step in enumerate(steps, start=1)]
    written = known.model_copy(update={"steps": renumbered}).model_dump(mode="json", exclude_none=True)
    system = HarborTrajectory.model_validate(written).steps[2]
    assert system.source == "system"
    assert (system.extra or {})[CONTEXT_MANAGEMENT_KEY] == dict(COMPACTION_MARKER)
    path = tmp_path / "trajectory.json"
    path.write_text(json.dumps(written), encoding="utf-8")
    read = read_trajectory(path)
    assert read.steps[2] == renumbered[2]
    assert [step.source for step in read.steps] == ["user", "agent", "system", "agent"]
