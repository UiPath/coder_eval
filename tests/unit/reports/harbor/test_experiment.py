"""``reports.harbor.experiment``: task files plus an experiment, one Harbor task per plan entry.

Each case compiles real task and experiment YAMLs with `compile_tasks`, as ``export -e`` does.
The layout is ``replicate_dir``'s, so a single replicate is ``<variant>/<task>/00`` and repeats
are ``00``, ``01``. A traversal refusal is the store's ``RunStoreError``, and the
unsupported-agent-field case asserts the plan refusal.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from coder_eval.cli import app
from coder_eval.pipeline.compile import compile_tasks
from coder_eval.pipeline.run_layout import RunStoreError
from coder_eval.reports.harbor.experiment import ExperimentExport, render_experiment
from coder_eval.reports.harbor.write import write_tree
from coder_eval.resolve.load import load_task
from coder_eval.schema.settings import Settings
from tests.unit.reports.harbor.conftest import export_options


BASE_TASK: dict[str, object] = {
    "task_id": "greet",
    "description": "Write a greeting to greeting.txt.",
    "agent": {"type": "claude-code"},
    "initial_prompt": "Write 'hello' to greeting.txt.",
    "sandbox": {"driver": "docker", "docker": {"image": "byod-custom-image:0.1.0", "network": "none"}},
    "success_criteria": [{"type": "file_exists", "path": "greeting.txt", "description": "exists"}],
}
SIMULATION = {"enabled": True, "persona": "a confused new user", "goal": "get the greeting written", "max_turns": 3}


def write_task(tmp_path: Path, overrides: dict[str, object] | None = None) -> Path:
    task_file = tmp_path / "task.yaml"
    task_file.write_text(yaml.safe_dump({**BASE_TASK, **(overrides or {})}, sort_keys=False), encoding="utf-8")
    return task_file


def write_experiment(tmp_path: Path, definition: dict[str, object]) -> Path:
    experiment = tmp_path / "experiment.yaml"
    experiment.write_text(yaml.safe_dump(definition, sort_keys=False), encoding="utf-8")
    return experiment


def export(tmp_path: Path, experiment: dict[str, object], task: dict[str, object] | None = None) -> ExperimentExport:
    plan = compile_tasks(
        [write_task(tmp_path, task)],
        experiment=write_experiment(tmp_path, experiment),
        options=export_options(),
        settings=Settings(runs_dir=tmp_path / "runs"),
    )
    result = render_experiment(plan, tmp_path / "out", version="1.0.0", environ={})
    for directory, tree in result.exported:
        write_tree(tree, directory)
    return result


def agent_task(directory: Path) -> dict[str, Any]:
    return yaml.safe_load((directory / "environment" / "coder-eval-task" / "task.yaml").read_text(encoding="utf-8"))


class TestRunLimitOnlyVariants:
    def test_two_variants_export_two_directories_with_distinct_timeouts(self, tmp_path: Path) -> None:
        variants = [
            {"variant_id": "fast", "run_limits": {"task_timeout": 60}},
            {"variant_id": "slow", "run_limits": {"task_timeout": 900}},
        ]
        result = export(tmp_path, {"experiment_id": "run-limit-ab", "variants": variants})
        assert len(result.exported) == 2
        assert result.skipped == []
        out = tmp_path / "out"
        assert "timeout_sec = 60.0" in (out / "fast" / "greet" / "00" / "task.toml").read_text(encoding="utf-8")
        assert "timeout_sec = 900.0" in (out / "slow" / "greet" / "00" / "task.toml").read_text(encoding="utf-8")

    def test_variant_prompt_override_lands_in_environment_task_yaml(self, tmp_path: Path) -> None:
        variants = [{"variant_id": "rewritten", "initial_prompt": "Write 'howdy' to greeting.txt."}]
        result = export(tmp_path, {"experiment_id": "prompt-ab", "variants": variants})
        assert len(result.exported) == 1
        directory = tmp_path / "out" / "rewritten" / "greet" / "00"
        assert "howdy" not in (directory / "instruction.md").read_text(encoding="utf-8")
        assert agent_task(directory)["initial_prompt"] == "Write 'howdy' to greeting.txt."


class TestAgentOverridesAreHonored:
    def test_variant_agent_model_override_is_exported_not_skipped(self, tmp_path: Path) -> None:
        variants = [
            {"variant_id": "haiku", "agent": {"model": "claude-haiku-4-5-20251001"}},
            {"variant_id": "sonnet", "agent": {"model": "claude-sonnet-4-6"}},
        ]
        result = export(tmp_path, {"experiment_id": "model-ab", "variants": variants})
        out = tmp_path / "out"
        assert {directory for directory, _ in result.exported} == {
            out / "haiku" / "greet" / "00",
            out / "sonnet" / "greet" / "00",
        }
        assert result.skipped == []
        assert agent_task(out / "haiku" / "greet" / "00")["agent"]["model"] == "claude-haiku-4-5-20251001"
        assert agent_task(out / "sonnet" / "greet" / "00")["agent"]["model"] == "claude-sonnet-4-6"

    def test_experiment_defaults_agent_override_is_exported(self, tmp_path: Path) -> None:
        experiment = {
            "experiment_id": "defaults-agent",
            "defaults": {"agent": {"permission_mode": "bypassPermissions"}},
            "variants": [{"variant_id": "only"}],
        }
        result = export(tmp_path, experiment)
        assert len(result.exported) == 1
        assert result.skipped == []

    def test_task_level_agent_config_alone_does_not_trip_the_skip(self, tmp_path: Path) -> None:
        result = export(tmp_path, {"experiment_id": "no-override", "variants": [{"variant_id": "only"}]})
        assert len(result.exported) == 1
        assert result.skipped == []


class TestUnhonorableOverridesAreSkipped:
    def test_variant_simulation_override_is_skipped_not_exported(self, tmp_path: Path) -> None:
        variants = [{"variant_id": "dialog", "simulation": SIMULATION}]
        result = export(tmp_path, {"experiment_id": "sim-ab", "variants": variants})
        assert result.exported == []
        assert [skip.key.variant_id for skip in result.skipped] == ["dialog"]
        assert "simulation" in result.skipped[0].reason

    def test_variant_with_no_simulation_override_still_exports_alongside_a_skipped_one(self, tmp_path: Path) -> None:
        variants = [{"variant_id": "unmodified"}, {"variant_id": "dialog", "simulation": SIMULATION}]
        result = export(tmp_path, {"experiment_id": "mixed", "variants": variants})
        assert [directory for directory, _ in result.exported] == [tmp_path / "out" / "unmodified" / "greet" / "00"]
        assert [skip.key.variant_id for skip in result.skipped] == ["dialog"]

    def test_a_variant_that_turns_simulation_off_exports(self, tmp_path: Path) -> None:
        variants = [{"variant_id": "plain", "simulation": {**SIMULATION, "enabled": False}}]
        result = export(tmp_path, {"experiment_id": "sim-off", "variants": variants})
        assert [directory.parent.parent.name for directory, _ in result.exported] == ["plain"]
        assert result.skipped == []


class TestReplicateFanOut:
    def test_repeats_produce_replicate_directories(self, tmp_path: Path) -> None:
        result = export(tmp_path, {"experiment_id": "reps", "variants": [{"variant_id": "baseline", "repeats": 3}]})
        out = tmp_path / "out"
        assert sorted(directory.relative_to(out).as_posix() for directory, _ in result.exported) == [
            "baseline/greet/00",
            "baseline/greet/01",
            "baseline/greet/02",
        ]

    def test_a_single_replicate_is_directory_00(self, tmp_path: Path) -> None:
        result = export(tmp_path, {"experiment_id": "no-reps", "variants": [{"variant_id": "only"}]})
        assert result.exported[0][0] == tmp_path / "out" / "only" / "greet" / "00"

    def test_a_dataset_row_is_one_directory_level(self, tmp_path: Path) -> None:
        dataset = {"rows": [{"id": "a", "word": "x"}, {"id": "b", "word": "y"}]}
        task = {"initial_prompt": "say ${row.word}", "dataset": dataset}
        result = export(tmp_path, {"experiment_id": "rows", "variants": [{"variant_id": "v"}]}, task)
        out = tmp_path / "out"
        assert sorted(directory.relative_to(out).as_posix() for directory, _ in result.exported) == [
            "v/greet/a/00",
            "v/greet/b/00",
        ]
        assert agent_task(out / "v" / "greet" / "a" / "00")["initial_prompt"] == "say x"

    def test_a_dataset_rows_exported_task_files_load(self, tmp_path: Path) -> None:
        task = {"initial_prompt": "say ${row.word}", "dataset": {"rows": [{"id": "a", "word": "x"}]}}
        export(tmp_path, {"experiment_id": "rows", "variants": [{"variant_id": "v"}]}, task)
        directory = tmp_path / "out" / "v" / "greet" / "a" / "00"
        for task_file in (
            directory / "environment" / "coder-eval-task" / "task.yaml",
            directory / "tests" / "task.yaml",
        ):
            assert load_task(task_file, environ={}).task.initial_prompt == "say x"


class TestStructuralRefusalsPerVariant:
    def test_non_docker_driver_variant_is_skipped_not_fatal(self, tmp_path: Path) -> None:
        result = export(
            tmp_path,
            {"experiment_id": "bad-driver", "variants": [{"variant_id": "only"}]},
            {"sandbox": {"driver": "tempdir"}},
        )
        assert result.exported == []
        assert len(result.skipped) == 1
        assert "sandbox.driver" in result.skipped[0].reason


class TestExportPathContainment:
    def test_traversal_variant_id_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(RunStoreError):
            export(tmp_path, {"experiment_id": "evil", "variants": [{"variant_id": "../../../../tmp/pwned"}]})
        assert not (tmp_path / "out").exists()
        assert not (tmp_path.parent / "tmp" / "pwned").exists()


def test_a_contract_refusal_is_a_clean_cli_error(tmp_path: Path) -> None:
    agent = {"type": "opencode", "model": "nope/nope"}
    task_file = write_task(tmp_path, {"agent": agent, "run_limits": {"max_usd": 1}})
    experiment = write_experiment(tmp_path, {"experiment_id": "e", "variants": [{"variant_id": "v"}]})
    result = CliRunner().invoke(app, ["export", str(task_file), "-e", str(experiment), "-o", str(tmp_path / "out")])
    assert result.exit_code == 1
    assert "run_limits.max_usd" in result.output
    assert not (tmp_path / "out").exists()


def test_an_unsupported_agent_field_is_dropped_with_a_warning(tmp_path: Path) -> None:
    task_file = write_task(tmp_path, {"agent": {"type": "codex", "permission_mode": "acceptEdits"}})
    experiment = write_experiment(tmp_path, {"experiment_id": "e", "variants": [{"variant_id": "v"}]})
    result = CliRunner().invoke(app, ["export", str(task_file), "-e", str(experiment), "-o", str(tmp_path / "out")])
    assert result.exit_code == 0, result.output
    (ignored,) = [line for line in result.stderr.splitlines() if " ignored " in line]
    assert ignored.startswith("warning: agent.permission_mode ignored (set by task): ")
    assert ignored.endswith(" (1 replicate(s))")
