"""One fixture per refusal class: the task loads, and the plan refuses it for the stated reason.

Each file's first comment line declares the class it must produce, and ``x<N>`` when the plan
reports N refusals of it, so the fixture is its own expectation and a silent change of class or
count fails here.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from coder_eval.resolve.load import load_experiments
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.plan import Plan, PlanErrors, compile_plan
from coder_eval.schema.inputs.experiment import ExperimentDefaults, ExperimentDefinition, ExperimentVariant
from coder_eval.schema.settings import Settings
from tests.unit.resolve.conftest import KEYED_HARNESS_SETTINGS


REJECTIONS = Path(__file__).parent / "fixtures" / "rejections"
_CREATED_AT = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
_DECLARED = "# rejects: "

_BEFORE_THE_VARIANTS = frozenset({"TaskDefinitionError", "ValueError"})
"""Classes raised while loading the file, before the variant fan-out, so they name no variant."""


def _declared(path: Path) -> tuple[str, int]:
    """The class a fixture declares on its first line, and how many refusals of it (default 1)."""
    first = path.read_text(encoding="utf-8").splitlines()[0]
    assert first.startswith(_DECLARED), f"{path.name} must declare its class on its first line"
    words = first.removeprefix(_DECLARED).split(" ")
    count = words[1] if len(words) > 1 and words[1].startswith("x") else "x1"
    return words[0], int(count.removeprefix("x"))


def _compile(task_file: Path, tmp_path: Path) -> Plan | PlanErrors:
    empty_plugin = tmp_path / "empty"
    empty_plugin.mkdir(exist_ok=True)
    environ = {"EMPTY_PLUGIN": str(empty_plugin)}
    experiment, default_experiment = load_experiments(None, environ=environ)
    return compile_plan(
        [task_file],
        experiment=experiment,
        default_experiment=default_experiment,
        options=PlanOptions(environ=environ, cwd=tmp_path, strict=True),
        settings=Settings(anthropic_api_key="test-key"),
        harness_settings=KEYED_HARNESS_SETTINGS,
        run_id="rejections",
        created_at=_CREATED_AT,
    )


def _fixtures() -> list[Path]:
    return sorted(REJECTIONS.glob("*.yaml"))


def test_there_is_a_fixture_for_every_refusal_class() -> None:
    declared = {_declared(p)[0] for p in _fixtures()}
    assert declared == {
        "HarnessContractError",
        "PluginStagingError",
        "EarlyStopConfigError",
        "RouteError",
        "TaskDefinitionError",
        "TaskResolutionError",
        "ValueError",
    }


@pytest.mark.parametrize("task_file", _fixtures(), ids=lambda p: p.stem)
def test_the_plan_refuses_it_with_the_declared_class(task_file: Path, tmp_path: Path) -> None:
    result = _compile(task_file, tmp_path)
    assert isinstance(result, PlanErrors), f"{task_file.name} compiled instead of being refused"
    expected_class, expected_count = _declared(task_file)
    assert len(result.errors) == expected_count
    assert all(error.error == expected_class for error in result.errors)


@pytest.mark.parametrize("task_file", _fixtures(), ids=lambda p: p.stem)
def test_every_refusal_names_the_file_and_the_variant(task_file: Path, tmp_path: Path) -> None:
    result = _compile(task_file, tmp_path)
    assert isinstance(result, PlanErrors)
    variant_id = None if _declared(task_file)[0] in _BEFORE_THE_VARIANTS else "default"
    for error in result.errors:
        assert error.task_file == str(task_file)
        assert error.variant_id == variant_id
        assert error.message


def test_a_row_that_substitutes_a_bad_regex_refuses_the_file(tmp_path: Path) -> None:
    """The template loads, since ``${row.pattern}`` compiles as a literal; the expanded row does not."""
    task_file = tmp_path / "bad_row_regex.yaml"
    task_file.write_text(
        (REJECTIONS / "dataset_duplicate_row_ids.yaml")
        .read_text(encoding="utf-8")
        .replace("{id: same, prompt: one}", "{id: a, prompt: one, pattern: ok}")
        .replace("{id: same, prompt: two}", "{id: b, prompt: two, pattern: '['}")
        .replace(
            "  - type: file_exists\n    path: out.txt\n",
            "  - type: file_matches_regex\n    path: out.txt\n    pattern: ${row.pattern}\n",
        ),
        encoding="utf-8",
    )
    result = _compile(task_file, tmp_path)
    assert isinstance(result, PlanErrors)
    assert len(result.errors) == 1
    assert "file_matches_regex.pattern is not a valid regex" in result.errors[0].message


class TestTheLayerThatSetTheValue:
    def test_a_task_level_refusal_names_the_task_layer(self, tmp_path: Path) -> None:
        result = _compile(REJECTIONS / "contract_permission_mode_on_codex.yaml", tmp_path)
        assert isinstance(result, PlanErrors)
        assert result.errors[0].path == "agent.permission_mode"
        assert result.errors[0].layer == "task"

    def test_each_violation_names_its_own_layer(self, tmp_path: Path) -> None:
        task_file = tmp_path / "two_layers.yaml"
        task_file.write_text(
            (REJECTIONS / "contract_permission_mode_on_codex.yaml")
            .read_text(encoding="utf-8")
            .replace("permission_mode: acceptEdits", "allowed_tools: [Bash]"),
            encoding="utf-8",
        )
        _, default_experiment = load_experiments(None, environ={})
        result = compile_plan(
            [task_file],
            experiment=ExperimentDefinition(
                experiment_id="e",
                defaults=ExperimentDefaults(agent={"permission_mode": "acceptEdits"}),
                variants=[ExperimentVariant(variant_id="default")],
            ),
            default_experiment=default_experiment,
            options=PlanOptions(environ={}, cwd=tmp_path, strict=True),
            settings=Settings(anthropic_api_key="test-key"),
            run_id="rejections",
            created_at=_CREATED_AT,
        )
        assert isinstance(result, PlanErrors)
        assert [(e.path, e.layer) for e in result.errors] == [
            ("agent.permission_mode", "experiment-defaults"),
            ("agent.allowed_tools", "task"),
        ]

    def test_a_refusal_with_no_lineage_path_reports_no_layer(self, tmp_path: Path) -> None:
        result = _compile(REJECTIONS / "plugins_no_skill.yaml", tmp_path)
        assert isinstance(result, PlanErrors)
        assert result.errors[0].path == "agent.plugins"
        assert result.errors[0].layer == "task"
