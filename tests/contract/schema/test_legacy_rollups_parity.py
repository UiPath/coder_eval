"""The 0.12.7 roll-up files that the bridge writes equal 0.12.7's own: on the migrated fixture runs,
and on an agentless two-variant run whose expected files the 0.12.16 code wrote
(ADR 0030#bridge-writes-0-12-rollups). The masks are named on each test, and `GOLDEN_TASKS_MEASURED`
is the one value that differs.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from coder_eval.cli import app
from coder_eval.pipeline.legacy.run import migrate_run
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_layout import EXPERIMENT_JSON, RUN_JSON, SUITE_JSON, VARIANT_JSON
from coder_eval.reports.publish import publish
from coder_eval.schema import settings as settings_module
from tests.contract.schema.legacy_compare import compare, new_keys
from tests.contract.schema.test_reindex_matches_old_run_json import _complete_runs
from tests.unit.resolve.conftest import REPO, clear_ambient_settings


GOLDEN = REPO / "fixtures" / "legacy" / "rollups" / "ab"
GOLDEN_VARIANTS = ("pos", "neg")
GOLDEN_SUITE = "label-suite"
DURATION_KEYS = ("duration_seconds", "average_duration", "total_duration_seconds")
"""The values that change from run to run; `_masked` hides each when it is a number that is not negative."""
GOLDEN_TASKS_MEASURED = 5
"""Each golden variant's ``tasks_measured``. 0.12.16 wrote 6, because it counted the 0.0 of the
``broken`` task, a ``BUILD_FAILED`` with no grade. The bridge takes the evidence of ``run.json``
(ADR 0030#bridge-rollups-measure-as-run-json), so that task is not measured."""


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _masked(value: Any) -> Any:
    """A copy of ``value`` where each non-negative number under a `DURATION_KEYS` key reads ``"<duration>"``."""
    if isinstance(value, dict):
        return {key: _duration(item) if key in DURATION_KEYS else _masked(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_masked(item) for item in value]
    return value


def _duration(value: Any) -> Any:
    number = isinstance(value, int | float) and not isinstance(value, bool)
    return "<duration>" if number and value >= 0 else value


def _migrated(run: Path, tmp_path: Path) -> Path:
    migrated = migrate_run(run, tmp_path / run.name, redactor=Redactor())
    publish(migrated.store, migrated.index)
    return tmp_path / run.name


def _without_total(experiment: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in experiment.items() if key != "total_duration_seconds"}


@pytest.mark.parametrize("run", _complete_runs(), ids=lambda path: path.name)
def test_the_experiment_matches_the_old_experiment_json(run: Path, tmp_path: Path) -> None:
    """Mask (a): durations within half the last digit the store writes; the total is the next test's."""
    old = _without_total(_read(run / EXPERIMENT_JSON))
    new = _without_total(_read(_migrated(run, tmp_path) / EXPERIMENT_JSON))
    assert compare(new, old, rounded_durations=True) == []
    assert new_keys(new, old) == []


@pytest.mark.parametrize("run", _complete_runs(), ids=lambda path: path.name)
def test_the_total_duration_is_not_later_than_the_old_one(run: Path, tmp_path: Path) -> None:
    """Mask (b): the old total was taken at the process end, after the last replicate."""
    old = _read(run / EXPERIMENT_JSON)["total_duration_seconds"]
    new = _read(_migrated(run, tmp_path) / EXPERIMENT_JSON)["total_duration_seconds"]
    assert 0 <= new <= old


@pytest.mark.parametrize("run", _complete_runs(), ids=lambda path: path.name)
def test_each_variant_json_is_the_old_variant_aggregate(run: Path, tmp_path: Path) -> None:
    """Mask (a), as the experiment's."""
    new_run = _migrated(run, tmp_path)
    aggregates = _read(run / EXPERIMENT_JSON)["variant_aggregates"]
    assert aggregates
    for variant, old in aggregates.items():
        new = _read(new_run / variant / VARIANT_JSON)
        assert compare(new, old, rounded_durations=True) == [], variant
        assert new_keys(new, old) == [], variant


@pytest.fixture(scope="module")
def golden_run(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One agentless run of the golden experiment, under the CLI tests' hermetic settings."""
    run_dir = tmp_path_factory.mktemp("rollups") / "run"
    tasks = sorted(str(path) for path in (GOLDEN / "tasks").glob("*.yaml"))
    args = ["run", *tasks, "-e", str(GOLDEN / "experiment.yaml"), "--run-dir", str(run_dir), "-j", "4"]
    with pytest.MonkeyPatch.context() as patch:
        clear_ambient_settings(patch)
        patch.setenv("TELEMETRY_ENABLED", "false")
        patch.setattr(settings_module, "load_dotenv", lambda *_, **__: False)
        result = CliRunner().invoke(app, args)
    assert result.exit_code == 1, result.output
    return run_dir


def _with_run_json_evidence(aggregate: dict[str, Any]) -> dict[str, Any]:
    return aggregate | {"tasks_measured": GOLDEN_TASKS_MEASURED}


def test_the_golden_experiment_matches_what_0_12_16_wrote(golden_run: Path) -> None:
    """Masked: the duration values (`DURATION_KEYS`). Changed: `GOLDEN_TASKS_MEASURED`."""
    new, expected = _read(golden_run / EXPERIMENT_JSON), _read(GOLDEN / "expected" / EXPERIMENT_JSON)
    expected["variant_aggregates"] = {
        variant: _with_run_json_evidence(aggregate) for variant, aggregate in expected["variant_aggregates"].items()
    }
    assert compare(_masked(new), _masked(expected)) == []
    assert new_keys(new, expected) == []


@pytest.mark.parametrize("variant", GOLDEN_VARIANTS)
def test_each_golden_variant_json_matches_what_0_12_16_wrote(golden_run: Path, variant: str) -> None:
    """Masked: the duration values (`DURATION_KEYS`). Changed: `GOLDEN_TASKS_MEASURED`."""
    new = _read(golden_run / variant / VARIANT_JSON)
    expected = _with_run_json_evidence(_read(GOLDEN / "expected" / EXPERIMENT_JSON)["variant_aggregates"][variant])
    assert compare(_masked(new), _masked(expected)) == []
    assert new_keys(new, expected) == []


@pytest.mark.parametrize("variant", GOLDEN_VARIANTS)
def test_each_golden_suite_json_matches_what_0_12_16_wrote(golden_run: Path, variant: str) -> None:
    """Nothing is masked: the counts, the stats, the samples, the aggregates and ``passed``."""
    new = _read(golden_run / variant / GOLDEN_SUITE / SUITE_JSON)
    expected = _read(GOLDEN / "expected" / variant / GOLDEN_SUITE / SUITE_JSON)
    assert compare(new, expected) == []
    assert new_keys(new, expected) == []


@pytest.mark.parametrize("variant", GOLDEN_VARIANTS)
def test_a_golden_suite_json_shows_the_run_json_metrics(golden_run: Path, variant: str) -> None:
    """The activation gate reads ``suite.json``; its metrics are the ``run.json`` tallies'."""
    suite = _read(golden_run / variant / GOLDEN_SUITE / SUITE_JSON)
    tally = _read(golden_run / RUN_JSON)["tallies"]["by_variant_suite"][f"{variant}/{GOLDEN_SUITE}"]
    stored = tally["suite"]["criterion_aggregates"]
    assert [agg["metrics"] for agg in suite["criterion_aggregates"]] == [agg["metrics"] for agg in stored]
    assert stored
