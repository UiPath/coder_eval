"""Every Harbor E2E scenario exports without a refusal: no docker, no network, no model."""

from __future__ import annotations

from pathlib import Path

import pytest

from coder_eval.pipeline.compile import compile_tasks
from coder_eval.reports.harbor.packager import render_export
from coder_eval.schema.settings import Settings
from tests.e2e.harbor.scenarios import SCENARIOS, Scenario
from tests.unit.reports.harbor.conftest import export_options


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[scenario.name for scenario in SCENARIOS])
def test_the_scenario_renders(scenario: Scenario, tmp_path: Path) -> None:
    assert scenario.task_file.is_file()
    plan = compile_tasks(
        [scenario.task_file],
        experiment=None,
        options=export_options(),
        settings=Settings(runs_dir=tmp_path / "runs"),
    )
    (entry,) = plan.tasks
    tree = render_export(entry, version="1.0.0", environ={})
    assert tree.files
