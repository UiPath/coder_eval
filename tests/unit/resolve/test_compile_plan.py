"""``compile_plan``: what it plans, what it skips, what it refuses, and what it records."""

from __future__ import annotations

import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

import pytest
import yaml

from coder_eval.env import host
from coder_eval.env.host import HostCli
from coder_eval.harness.base import Harness
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_layout import refuse_reserved_names
from coder_eval.pipeline.run_store import RunStore
from coder_eval.resolve import checks as checks_module
from coder_eval.resolve import plugins as plugins_module
from coder_eval.resolve.checks import LIMITS_TIMEOUT_WARNING, limits_warnings
from coder_eval.resolve.load import legacy_key_reason, load_experiment
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.plan import Plan, PlanErrors, compile_plan
from coder_eval.resolve.plugins import PluginReads, plugin_sources, scan_plugin_skills
from coder_eval.resolve.render import render_plan
from coder_eval.schema.inputs.enums import ApiBackend, PermissionMode, PreservationMode
from coder_eval.schema.inputs.experiment import ExperimentDefaults, ExperimentDefinition, ExperimentVariant
from coder_eval.schema.inputs.routing import LiteLLMRoute
from coder_eval.schema.inputs.simulation import DEFAULT_SIMULATOR_MODEL
from coder_eval.schema.inputs.task import ResolvedTask, TaskDefinition
from coder_eval.schema.records.common import naive_utc
from coder_eval.schema.records.plan import IgnoredInput, Routes, StagedPlugins, TaskPlan, plan_differences, plan_digest
from coder_eval.schema.settings import Settings
from coder_eval_codex.settings import CodexSettings
from tests.unit.resolve.conftest import KEYED_HARNESS_SETTINGS, REPO, default_experiment, plugin_root, write_task_yaml


_CREATED_AT = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
_SETTINGS = Settings(anthropic_api_key="test-key")


def _compile(
    task_files: list[Path],
    *,
    experiment: ExperimentDefinition | None = None,
    options: PlanOptions | None = None,
    settings: Settings | None = None,
) -> Plan | PlanErrors:
    experiment = experiment or ExperimentDefinition(experiment_id="exp", variants=[ExperimentVariant(variant_id="v")])
    return compile_plan(
        task_files,
        experiment=experiment,
        default_experiment=default_experiment(),
        options=options or PlanOptions(),
        settings=settings or _SETTINGS,
        run_id="run-1",
        created_at=_CREATED_AT,
        harness_settings=KEYED_HARNESS_SETTINGS,
    )


def _plan(result: Plan | PlanErrors) -> Plan:
    assert isinstance(result, Plan), f"expected a Plan, got {result}"
    return result


class TestWhatItPlans:
    def test_two_variants_name_the_skipped_reference_files_once(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (tmp_path / "ref").mkdir()
        (tmp_path / "ref" / "a.txt").write_text("a", encoding="utf-8")
        (tmp_path / "ref" / "blob.bin").write_bytes(b"\xff\xfe\x00")
        judge = {"type": "llm_judge", "description": "j", "prompt": "p"}
        extras = {"reference": {"directory": "ref"}, "success_criteria": [judge]}
        task_file = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"}, **extras)
        variants = [ExperimentVariant(variant_id=name) for name in ("v", "w")]
        experiment = ExperimentDefinition(experiment_id="exp", variants=variants)
        assert len(_plan(_compile([task_file], experiment=experiment)).tasks) == 2
        assert len([record for record in caplog.records if "blob.bin" in record.getMessage()]) == 1

    def test_one_task_one_variant_is_one_replicate(self, tmp_path: Path) -> None:
        result = _plan(_compile([write_task_yaml(tmp_path, "t", agent={"type": "claude-code"})]))
        assert len(result.tasks) == 1
        assert result.tasks[0].key.variant_id == "v"
        assert result.tasks[0].key.replicate == 0

    def test_the_plan_carries_the_run_id_and_the_clock_it_was_given(self, tmp_path: Path) -> None:
        result = _plan(_compile([write_task_yaml(tmp_path, "t", agent={"type": "claude-code"})]))
        assert result.run_id == "run-1"
        assert result.created_at == naive_utc(_CREATED_AT)
        assert result.experiment_id == "exp"

    def test_the_plan_carries_the_experiment_description(self, tmp_path: Path) -> None:
        experiment = ExperimentDefinition(
            experiment_id="exp", description="  x\n", variants=[ExperimentVariant(variant_id="v")]
        )
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"})
        assert _plan(_compile([task], experiment=experiment)).experiment_description == "x"

    def test_an_experiment_without_a_description_gives_none(self, tmp_path: Path) -> None:
        result = _plan(_compile([write_task_yaml(tmp_path, "t", agent={"type": "claude-code"})]))
        assert result.experiment_description is None

    def test_every_variant_gets_its_own_replicate(self, tmp_path: Path) -> None:
        experiment = ExperimentDefinition(
            experiment_id="exp",
            variants=[ExperimentVariant(variant_id="a"), ExperimentVariant(variant_id="b")],
        )
        result = _plan(_compile([write_task_yaml(tmp_path, "t", agent={"type": "claude-code"})], experiment=experiment))
        assert {t.key.variant_id for t in result.tasks} == {"a", "b"}

    def test_repeats_fan_out(self, tmp_path: Path) -> None:
        result = _plan(
            _compile([write_task_yaml(tmp_path, "t", agent={"type": "claude-code"})], options=PlanOptions(repeats=3))
        )
        assert sorted(t.key.replicate for t in result.tasks) == [0, 1, 2]

    def test_n_trials_beats_repeats_under_simulation(self, tmp_path: Path) -> None:
        task = write_task_yaml(
            tmp_path,
            "t",
            agent={"type": "claude-code"},
            initial_prompt=None,
            simulation={"enabled": True, "persona": "u", "goal": "g", "n_trials": 4},
        )
        result = _plan(_compile([task], options=PlanOptions(repeats=2)))
        assert len(result.tasks) == 4

    @pytest.mark.parametrize("layer", ["defaults", "variant"])
    def test_an_experiment_that_enables_simulation_plans_a_task_without_a_prompt(
        self, tmp_path: Path, layer: str
    ) -> None:
        simulation = {"enabled": True, "persona": "u", "goal": "g"}
        experiment = ExperimentDefinition(
            experiment_id="exp",
            defaults=ExperimentDefaults(simulation=simulation) if layer == "defaults" else None,
            variants=[ExperimentVariant(variant_id="v", simulation=simulation if layer == "variant" else None)],
        )
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"}, initial_prompt=None)
        assert len(_plan(_compile([task], experiment=experiment)).tasks) == 1

    def test_a_scripted_task_plans_with_no_simulator_route(self, tmp_path: Path) -> None:
        task = write_task_yaml(
            tmp_path,
            "t",
            agent={"type": "claude-code"},
            initial_prompt=None,
            simulation={"enabled": True, "turns": ["a"]},
        )
        (entry,) = _plan(_compile([task])).tasks
        assert entry.routes.simulator is None
        assert entry.task.initial_prompt is None

    def test_an_experiment_mutation_on_a_scripted_task_is_refused(self, tmp_path: Path) -> None:
        experiment = ExperimentDefinition(
            experiment_id="exp",
            defaults=ExperimentDefaults(prompt_mutations=[{"type": "suffix", "content": "post"}]),
            variants=[ExperimentVariant(variant_id="v")],
        )
        task = write_task_yaml(
            tmp_path,
            "t",
            agent={"type": "claude-code"},
            initial_prompt=None,
            simulation={"enabled": True, "turns": ["a"]},
        )
        result = _compile([task], experiment=experiment)
        assert isinstance(result, PlanErrors)
        assert [e.message for e in result.errors] == [
            "prompt_mutations rewrite initial_prompt, and task 't' has none: a simulated task's opener comes "
            + "from the simulator, a scripted task's from simulation.turns, and a type: none task sends none"
        ]

    @staticmethod
    def _scripted_refusals(
        tmp_path: Path, experiment: ExperimentDefinition | None = None, **simulation: Any
    ) -> list[tuple[str, str | None]]:
        task = write_task_yaml(
            tmp_path,
            "t",
            agent={"type": "claude-code"},
            initial_prompt=None,
            simulation={"enabled": True, "turns": ["a", "b"], **simulation},
        )
        result = _compile([task], experiment=experiment)
        assert isinstance(result, PlanErrors)
        return [(e.message, e.layer) for e in result.errors]

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("max_turns", 2),
            ("max_reply_tokens", 2048),
            ("effort", "low"),
            ("persona", "a tester"),
            ("goal", "ship it"),
            ("constraints", ["be brief"]),
            ("model", "another-model"),
            ("stop_token", "<<<DONE>>>"),
            ("check_criteria", "every_turn"),
        ],
    )
    def test_a_model_user_field_beside_turns_is_refused_by_name(self, tmp_path: Path, field: str, value: Any) -> None:
        assert self._scripted_refusals(tmp_path, **{field: value}) == [
            (f"simulation.turns scripts the user, so {field} must be left out", "task")
        ]

    def test_every_field_that_differs_is_named(self, tmp_path: Path) -> None:
        ((message, _),) = self._scripted_refusals(tmp_path, persona="a tester", max_turns=2)
        assert message == "simulation.turns scripts the user, so persona, max_turns must be left out"

    def test_stop_on_criteria_pass_beside_turns_is_refused(self, tmp_path: Path) -> None:
        ((message, _),) = self._scripted_refusals(tmp_path, stop_on_criteria_pass=True, check_criteria="both")
        assert message == "simulation.turns scripts the user, so stop_on_criteria_pass, check_criteria must be left out"

    @pytest.mark.parametrize("layer", ["experiment-defaults", "variant"])
    def test_an_experiment_layer_model_user_field_is_refused(self, tmp_path: Path, layer: str) -> None:
        simulation = {"persona": "a user"}
        experiment = ExperimentDefinition(
            experiment_id="exp",
            defaults=ExperimentDefaults(simulation=simulation) if layer == "experiment-defaults" else None,
            variants=[ExperimentVariant(variant_id="v", simulation=simulation if layer == "variant" else None)],
        )
        ((message, _),) = self._scripted_refusals(tmp_path, experiment)
        assert message == "simulation.turns scripts the user, so persona must be left out"

    @staticmethod
    def _simulated(tmp_path: Path, **simulation: Any) -> Path:
        return write_task_yaml(
            tmp_path,
            "t",
            agent={"type": "claude-code"},
            initial_prompt=None,
            simulation={"enabled": True, "persona": "u", "goal": "g", **simulation},
        )

    def test_a_simulator_model_that_takes_only_adaptive_thinking_plans(self, tmp_path: Path) -> None:
        (entry,) = _plan(_compile([self._simulated(tmp_path, model="claude-sonnet-5-6")])).tasks
        assert entry.task.simulation.model == "claude-sonnet-5-6"  # type: ignore[union-attr]

    def test_the_default_simulator_model_plans(self, tmp_path: Path) -> None:
        (entry,) = _plan(_compile([self._simulated(tmp_path)])).tasks
        assert entry.task.simulation.model == DEFAULT_SIMULATOR_MODEL  # type: ignore[union-attr]

    @staticmethod
    def _judged(tmp_path: Path, *, checker_context: dict[str, Any] | None = None, **judge: Any) -> Path:
        criterion = {"type": "llm_judge", "description": "j", "prompt": "Is it good?", **judge}
        extras: dict[str, Any] = {"checker_context": checker_context} if checker_context is not None else {}
        return write_task_yaml(tmp_path, "t", agent={"type": "claude-code"}, success_criteria=[criterion], **extras)

    @pytest.mark.parametrize(
        ("judge", "checker_context", "model"),
        [
            ({"model": "claude-opus-4-7"}, None, "claude-opus-4-7"),
            ({}, {"api_route": {"model": "claude-sonnet-5-5"}}, "claude-sonnet-5-5"),
        ],
        ids=["criterion-model", "route-model"],
    )
    def test_a_judge_temperature_that_the_model_refuses_is_refused(
        self, tmp_path: Path, judge: dict[str, Any], checker_context: dict[str, Any] | None, model: str
    ) -> None:
        result = _compile([self._judged(tmp_path, checker_context=checker_context, temperature=0.7, **judge)])
        assert isinstance(result, PlanErrors)
        assert [(e.path, e.message) for e in result.errors] == [
            (
                "success_criteria[0].temperature",
                f"success_criteria[0].temperature 0.7 cannot reach the judge: {model!r} takes only adaptive "
                + "thinking and refuses a temperature. Remove temperature, or judge on a model that takes one",
            )
        ]

    @pytest.mark.parametrize(
        ("judge", "checker_context"),
        [
            ({"model": "claude-opus-4-7", "temperature": 0.0}, None),
            ({"model": "claude-opus-4-7"}, None),
            ({"model": "claude-sonnet-4-6", "temperature": 0.7}, None),
            ({"temperature": 0.7}, None),
            ({"model": "claude-opus-4-7", "temperature": 0.7, "enabled": False}, None),
            (
                {"model": "claude-opus-4-7", "temperature": 0.7},
                {"api_route": {"route": "litellm", "model": "claude-opus-4-7"}},
            ),
        ],
        ids=["zero", "default", "takes-a-temperature", "default-judge-model", "disabled", "litellm"],
    )
    def test_a_judge_temperature_that_reaches_the_judge_plans(
        self, tmp_path: Path, judge: dict[str, Any], checker_context: dict[str, Any] | None
    ) -> None:
        _plan(_compile([self._judged(tmp_path, checker_context=checker_context, **judge)]))

    def test_a_variant_prompt_plans_a_task_without_one(self, tmp_path: Path) -> None:
        experiment = ExperimentDefinition(
            experiment_id="exp", variants=[ExperimentVariant(variant_id="v", initial_prompt="from the variant")]
        )
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"}, initial_prompt=None)
        (entry,) = _plan(_compile([task], experiment=experiment)).tasks
        assert entry.task.initial_prompt == "from the variant"
        assert entry.lineage["initial_prompt"].source == "variant"

    def test_an_experiment_none_agent_plans_a_task_with_no_type_and_no_prompt(self, tmp_path: Path) -> None:
        experiment = ExperimentDefinition(
            experiment_id="exp",
            defaults=ExperimentDefaults(agent={"type": "none"}),
            variants=[ExperimentVariant(variant_id="v")],
        )
        task = write_task_yaml(tmp_path, "t", agent=None, initial_prompt=None)
        (entry,) = _plan(_compile([task], experiment=experiment)).tasks
        assert entry.task.is_none_agent
        assert entry.task.initial_prompt is None

    def test_a_none_task_with_a_prompt_plans_under_a_variant_that_sets_a_real_kind(self, tmp_path: Path) -> None:
        """The `type: none` contract reads the resolved kind, not the task file's."""
        experiment = ExperimentDefinition(
            experiment_id="exp", variants=[ExperimentVariant(variant_id="v", agent={"type": "claude-code"})]
        )
        task = write_task_yaml(tmp_path, "t", agent={"type": "none"}, initial_prompt="do it")
        (entry,) = _plan(_compile([task], experiment=experiment)).tasks
        assert (str(entry.task.agent.type), entry.task.initial_prompt) == ("claude-code", "do it")  # type: ignore[union-attr]

    def test_a_task_with_no_prompt_and_no_layer_help_is_refused_at_resolve(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"}, initial_prompt=None)
        result = _compile([task])
        assert isinstance(result, PlanErrors)
        (error,) = result.errors
        assert error.error == "ValidationError"
        assert "validation error for ResolvedTask" in error.message
        assert "'initial_prompt' must be provided" in error.message

    def test_a_dataset_task_with_no_prompt_is_refused_once(self, tmp_path: Path) -> None:
        """The refusal hides the row's input, so the rows' identical refusals are reported once."""
        task = write_task_yaml(
            tmp_path,
            "t",
            agent={"type": "claude-code"},
            initial_prompt=None,
            dataset={"rows": [{"id": "a"}, {"id": "b"}]},
        )
        result = _compile([task])
        assert isinstance(result, PlanErrors)
        (error,) = result.errors
        assert error.error == "ValidationError"
        assert "'initial_prompt' must be provided" in error.message

    def test_a_dataset_fans_out_per_row(self, tmp_path: Path) -> None:
        task = write_task_yaml(
            tmp_path,
            "suite",
            agent={"type": "claude-code"},
            initial_prompt="do ${row.what}",
            dataset={"rows": [{"id": "r1", "what": "one"}, {"id": "r2", "what": "two"}]},
        )
        result = _plan(_compile([task]))
        assert sorted(t.key.task_id for t in result.tasks) == ["suite/r1", "suite/r2"]

    def test_a_row_placeholder_in_a_load_time_check_plans(self, tmp_path: Path) -> None:
        """Load-time checks run before ``${row.x}`` is filled in; the expanded row is checked after."""
        check = {
            "type": "json_check",
            "path": "o.json",
            "description": "d",
            "assertions": [{"expression": "${row.expr}", "operator": "regex", "expected": "${row.want}"}],
        }
        rows = [{"id": "r1", "expr": "a.b", "want": "^x"}, {"id": "r2", "expr": "c", "want": "y$"}]
        good = write_task_yaml(
            tmp_path, "suite", agent={"type": "claude-code"}, success_criteria=[check], dataset={"rows": rows}
        )
        assert [t.key.task_id for t in _plan(_compile([good])).tasks] == ["suite/r1", "suite/r2"]
        bad = write_task_yaml(
            tmp_path,
            "bad",
            agent={"type": "claude-code"},
            success_criteria=[check],
            dataset={"rows": [{"id": "r1", "expr": "a.[", "want": "^x"}]},
        )
        refused = _compile([bad])
        assert isinstance(refused, PlanErrors)
        assert any("is not JMESPath" in error.message for error in refused.errors)

    def test_a_variant_cannot_see_the_dataset(self, tmp_path: Path) -> None:
        """Fan-out runs before variant resolution, so the expanded task carries no dataset."""
        task = write_task_yaml(
            tmp_path,
            "suite",
            agent={"type": "claude-code"},
            initial_prompt="do ${row.what}",
            dataset={"rows": [{"id": "r1", "what": "one"}]},
        )
        result = _plan(_compile([task]))
        assert all(t.task is not None and t.task.dataset is None for t in result.tasks)

    def test_the_order_is_interleaved_by_replicate(self, tmp_path: Path) -> None:
        one = write_task_yaml(tmp_path, "one", agent={"type": "claude-code"})
        two = write_task_yaml(tmp_path, "two", agent={"type": "claude-code"})
        result = _plan(_compile([one, two], options=PlanOptions(repeats=2)))
        assert [(t.key.task_id, t.key.replicate) for t in result.tasks] == [
            ("one", 0),
            ("two", 0),
            ("one", 1),
            ("two", 1),
        ]


class TestWhatItRecords:
    def _one(self, tmp_path: Path, **extras: Any) -> Any:
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"}, **extras)
        return _plan(_compile([task])).tasks[0], task

    def test_the_authored_mapping_is_what_the_yaml_said(self, tmp_path: Path) -> None:
        entry, task_file = self._one(tmp_path)
        assert entry.authored == yaml.safe_load(task_file.read_text(encoding="utf-8"))

    def test_a_relative_and_an_absolute_spelling_compile_to_one_digest(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"})
        absolute = _plan(_compile([task]))
        relative = _plan(_compile([Path("t.yaml")], options=PlanOptions(cwd=tmp_path)))
        assert plan_digest(absolute) == plan_digest(relative)

    def test_an_unseeded_stratified_draw_compiles_to_one_digest_per_run_id(self, tmp_path: Path) -> None:
        """``--resume`` compiles again with the run's id, so it must draw the same rows."""
        rows = [{"id": f"r{i}", "expected_skill": "a" if i < 10 else "b"} for i in range(20)]
        task = write_task_yaml(
            tmp_path, "t", agent={"type": "claude-code"}, dataset={"rows": rows, "sample_per_stratum": 1}
        )
        first, second = _plan(_compile([task])), _plan(_compile([task]))
        assert len(first.tasks) == 2
        assert plan_digest(first) == plan_digest(second)

    @pytest.mark.parametrize(
        ("options", "count"),
        [(PlanOptions(max_rows=3), 3), (PlanOptions(sample_per_stratum=1), 2)],
        ids=["max_rows", "sample_per_stratum"],
    )
    def test_the_row_caps_of_the_options_reach_the_dataset(
        self, tmp_path: Path, options: PlanOptions, count: int
    ) -> None:
        rows = [{"id": f"r{i}", "expected_skill": "a" if i < 10 else "b"} for i in range(20)]
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"}, dataset={"rows": rows})
        assert len(_plan(_compile([task], options=options)).tasks) == count

    def test_another_cwd_compiles_to_the_same_digest(self, tmp_path: Path) -> None:
        (tmp_path / "sub").mkdir()
        (tmp_path / "other").mkdir()
        write_task_yaml(tmp_path / "sub", "t", agent={"type": "claude-code"})
        from_root = _plan(_compile([Path("sub/t.yaml")], options=PlanOptions(cwd=tmp_path)))
        from_other = _plan(_compile([Path("../sub/t.yaml")], options=PlanOptions(cwd=tmp_path / "other")))
        assert plan_digest(from_root) == plan_digest(from_other)

    def test_a_symlinked_spelling_is_the_real_path(self, tmp_path: Path) -> None:
        (tmp_path / "real").mkdir()
        task = write_task_yaml(tmp_path / "real", "t", agent={"type": "claude-code"})
        (tmp_path / "link").symlink_to(tmp_path / "real")
        entry = _plan(_compile([tmp_path / "link" / "t.yaml"])).tasks[0]
        assert entry.source_file == entry.row_task_path == os.path.realpath(task)

    def test_a_file_link_resolves_its_references_from_the_links_directory(self, tmp_path: Path) -> None:
        for directory in ("shared", "tasks"):
            (tmp_path / directory).mkdir()
            (tmp_path / directory / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
        write_task_yaml(
            tmp_path / "shared",
            "t",
            agent={"type": "claude-code"},
            sandbox={"driver": "tempdir", "docker": {"dockerfile_path": "Dockerfile"}},
        )
        (tmp_path / "tasks" / "t.yaml").symlink_to(Path("..") / "shared" / "t.yaml")
        entry = _plan(_compile([Path("tasks/t.yaml")], options=PlanOptions(cwd=tmp_path))).tasks[0]
        assert entry.source_file == str(Path(os.path.realpath(tmp_path / "tasks")) / "t.yaml")
        assert entry.task.sandbox.docker.dockerfile_path == str(
            Path(os.path.realpath(tmp_path / "tasks")) / "Dockerfile"
        )

    def test_one_file_given_twice_compiles_once(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"})
        result = _plan(_compile([task, Path("./t.yaml")], options=PlanOptions(cwd=tmp_path)))
        assert len(result.tasks) == 1

    def test_a_skipped_file_is_recorded_by_its_real_path(self, tmp_path: Path) -> None:
        (tmp_path / "real").mkdir()
        task = write_task_yaml(tmp_path / "real", "t", agent={"type": "claude-code"}, skip=True)
        (tmp_path / "link").symlink_to(tmp_path / "real")
        result = _plan(_compile([Path("link/t.yaml")], options=PlanOptions(cwd=tmp_path)))
        assert [skipped.path for skipped in result.skipped] == [os.path.realpath(task)]

    @pytest.mark.parametrize(
        "criterion",
        [
            {"type": "file_exists", "path": "test.py", "description": "File exists"},
            {"type": "llm_judge", "description": "j", "prompt": "Is it good?"},
        ],
        ids=["judgeless", "judged"],
    )
    def test_a_plan_does_not_depend_on_the_api_key(self, tmp_path: Path, criterion: dict[str, str]) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"}, success_criteria=[criterion])
        keyed = _plan(_compile([task], settings=Settings(anthropic_api_key="k")))
        keyless = _plan(_compile([task], settings=Settings(anthropic_api_key=None)))
        assert plan_digest(keyed) == plan_digest(keyless)

    def test_the_source_yaml_and_file_are_recorded(self, tmp_path: Path) -> None:
        entry, task_file = self._one(tmp_path)
        assert entry.source_yaml == task_file.read_text(encoding="utf-8")
        assert entry.source_file == entry.row_task_path == str(task_file)

    def test_the_harness_ref_carries_the_contract_and_no_version(self, tmp_path: Path) -> None:
        """The version is probed at execute, never here."""
        entry, _ = self._one(tmp_path)
        assert entry.harness.kind == "claude-code"
        assert entry.harness.version is None
        assert entry.harness.contract is not None

    def test_the_lineage_is_the_merge_s_own(self, tmp_path: Path) -> None:
        entry, _ = self._one(tmp_path)
        assert entry.lineage["agent.type"].source == "task"

    def test_a_tempdir_task_records_no_image(self, tmp_path: Path) -> None:
        entry, _ = self._one(tmp_path)
        assert entry.image is None
        assert entry.driver == "tempdir"
        assert entry.preservation is PreservationMode.MOVE_ON_WRITE

    def test_a_docker_task_records_its_image_without_a_digest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The digest is known once the docker driver builds the image."""
        monkeypatch.setattr(host, "POSIX", True)
        entry, _ = self._one(tmp_path, sandbox={"driver": "docker"})
        assert entry.image is not None
        assert entry.image.digest is None
        assert entry.preservation is PreservationMode.DIRECT_WRITE

    def test_an_explicit_preservation_mode_wins(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"})
        result = _plan(_compile([task], options=PlanOptions(preservation_mode=PreservationMode.NONE)))
        assert result.tasks[0].preservation is PreservationMode.NONE

    def test_the_tags_are_carried(self, tmp_path: Path) -> None:
        entry, _ = self._one(tmp_path, tags=["smoke"])
        assert entry.row_tags == ["smoke"]

    def test_the_driver_task_path_and_tags_are_read_off_the_task_not_stored(self, tmp_path: Path) -> None:
        """Only `migrate` sets ``task_path`` and ``tags``; ``driver`` is a property."""
        entry, task_file = self._one(tmp_path, tags=["smoke"])
        dumped = entry.model_dump()
        assert "driver" not in dumped
        assert (dumped["task_path"], dumped["tags"]) == (None, None)
        assert (entry.driver, entry.row_tags, entry.row_task_path) == ("tempdir", ["smoke"], str(task_file))

    def test_no_template_sources_means_no_digest(self, tmp_path: Path) -> None:
        entry, _ = self._one(tmp_path)
        assert entry.template_digest is None

    def test_template_sources_produce_a_digest(self, tmp_path: Path) -> None:
        (tmp_path / "tpl").mkdir()
        (tmp_path / "tpl" / "f.txt").write_text("x", encoding="utf-8")
        entry, _ = self._one(
            tmp_path, sandbox={"driver": "tempdir", "template_sources": [{"type": "template_dir", "path": "tpl"}]}
        )
        assert entry.template_digest is not None
        assert len(entry.template_digest) == 64

    def test_an_edit_under_the_template_dir_changes_the_digest(self, tmp_path: Path) -> None:
        (tmp_path / "tpl").mkdir()
        (tmp_path / "tpl" / "f.txt").write_text("x", encoding="utf-8")
        sandbox = {"driver": "tempdir", "template_sources": [{"type": "template_dir", "path": "tpl"}]}
        before, _ = self._one(tmp_path, sandbox=sandbox)
        (tmp_path / "tpl" / "f.txt").write_text("y", encoding="utf-8")
        after, _ = self._one(tmp_path, sandbox=sandbox)
        assert before.template_digest != after.template_digest

    def test_another_commit_of_the_same_repo_changes_the_digest(self, tmp_path: Path) -> None:
        def digest(commit: str) -> str | None:
            source = {"type": "repo", "url": "https://example.invalid/r.git", "commit": commit}
            entry, _ = self._one(tmp_path, sandbox={"driver": "tempdir", "template_sources": [source]})
            return entry.template_digest

        assert digest("a" * 40) != digest("b" * 40)

    def test_plugins_record_absolute_sources_and_digests(self, tmp_path: Path) -> None:
        root = plugin_root(tmp_path, "alpha", "beta")
        task = write_task_yaml(
            tmp_path, "t", agent={"type": "claude-code", "plugins": [{"type": "local", "path": str(root)}]}
        )
        entry = _plan(_compile([task])).tasks[0]
        staged = entry.staged_plugins
        assert staged is not None
        assert staged.sources == [str(root.resolve())]
        assert Path(staged.sources[0]).is_absolute()
        assert staged.skills_offered == ["alpha", "beta"]
        assert sorted(staged.digests) == ["alpha", "beta"]

    def test_no_plugins_records_none(self, tmp_path: Path) -> None:
        entry, _ = self._one(tmp_path)
        assert entry.staged_plugins is None

    def test_the_routes_are_resolved(self, tmp_path: Path) -> None:
        entry, _ = self._one(tmp_path)
        assert entry.routes.agent is not None
        assert entry.routes.judge is None


class TestWhatItSkips:
    def test_a_skip_true_task_is_skipped_with_its_reason(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"}, skip=True)
        result = _plan(_compile([task]))
        assert result.tasks == []
        assert result.skipped[0].reason == "skip: true (task_id='t')"

    def test_a_skipped_task_whose_criterion_type_is_not_installed_is_refused(self, tmp_path: Path) -> None:
        criteria = [{"type": "not_installed", "description": "d"}]
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"}, skip=True, success_criteria=criteria)
        result = _compile([task])
        assert isinstance(result, PlanErrors)
        assert "unknown criterion type 'not_installed'" in result.errors[0].message

    def test_include_skipped_resolves_it_anyway(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"}, skip=True)
        result = _plan(_compile([task], options=PlanOptions(include_skipped=True)))
        assert len(result.tasks) == 1
        assert result.skipped == []


class TestWhatItRefuses:
    def test_a_missing_file_is_refused(self, tmp_path: Path) -> None:
        result = _compile([tmp_path / "absent.yaml"])
        assert isinstance(result, PlanErrors)
        assert [error.error for error in result.errors] == ["FileNotFoundError"]

    def test_an_invalid_yaml_file_is_refused(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.yaml"
        bad.write_text("task_id: [unclosed\n", encoding="utf-8")
        result = _compile([bad])
        assert isinstance(result, PlanErrors)
        assert result.errors[0].task_file == str(bad)
        assert result.errors[0].variant_id is None

    def test_one_bad_file_refuses_the_plan_beside_a_good_one(self, tmp_path: Path) -> None:
        good = write_task_yaml(tmp_path, "good", agent={"type": "claude-code"})
        result = _compile([tmp_path / "absent.yaml", good])
        assert isinstance(result, PlanErrors)
        assert [error.error for error in result.errors] == ["FileNotFoundError"]

    def test_an_undefined_template_variable_is_refused(self, tmp_path: Path) -> None:
        task = write_task_yaml(
            tmp_path,
            "t",
            agent={"type": "claude-code"},
            sandbox={"driver": "tempdir", "template_sources": [{"type": "template_dir", "path": "$NOT_SET_ANYWHERE"}]},
        )
        result = _compile([task])
        assert isinstance(result, PlanErrors)
        assert result.errors[0].error == "TaskDefinitionError"
        assert result.errors[0].message.startswith("Invalid task definition: ")
        assert "$NOT_SET_ANYWHERE" in result.errors[0].message

    def test_an_unknown_top_level_key_is_refused_not_skipped(self, tmp_path: Path) -> None:
        """A typo'd key is a task the run cannot honour, not a file it could not read."""
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"}, agnet={"type": "claude-code"})
        result = _compile([task])
        assert isinstance(result, PlanErrors)
        assert result.errors[0].error == "TaskDefinitionError"
        assert "agnet" in result.errors[0].message

    def test_a_nested_unknown_key_is_refused(self, tmp_path: Path) -> None:
        """``extra="forbid"`` on the sub-model is what makes this reach the same refusal."""
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code", "modle": "haiku"})
        result = _compile([task])
        assert isinstance(result, PlanErrors)
        assert result.errors[0].error == "TaskDefinitionError"
        assert "modle" in result.errors[0].message

    def test_a_harness_preflight_problem_refuses_the_task_with_its_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """arch#resolution-plan: what the harness can refuse without an environment is refused at `plan`."""
        from coder_eval.harness.protocol import PreflightProblem
        from coder_eval.harness.registry import registry

        problem = PreflightProblem(message="sdk_options key 'nope' is no field", path="agent.sdk_options")
        monkeypatch.setattr(
            registry()["claude-code"],
            "preflight",
            classmethod(lambda cls, config, settings, harness_settings: [problem]),
        )
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"})
        result = _compile([task])
        assert isinstance(result, PlanErrors)
        assert result.errors[0].error == "HarnessContractError"
        assert result.errors[0].message == problem.message
        assert result.errors[0].path == "agent.sdk_options"

    def test_a_silent_preflight_plans_the_task(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"})
        assert len(_plan(_compile([task])).tasks) == 1

    @pytest.mark.parametrize(
        ("body", "holds"),
        [("", "nothing"), ("- one\n- two\n", "list"), ("just a string\n", "str")],
        ids=["empty", "list", "scalar"],
    )
    def test_a_document_that_is_not_a_task_mapping_is_refused(self, tmp_path: Path, body: str, holds: str) -> None:
        """An empty or truncated task file must not leave the suite quietly."""
        bad = tmp_path / "shape.yaml"
        bad.write_text(body, encoding="utf-8")
        result = _compile([bad])
        assert isinstance(result, PlanErrors)
        assert result.errors[0].error == "TaskDefinitionError"
        assert f"holds {holds}" in result.errors[0].message

    @pytest.mark.parametrize(
        ("body", "key"),
        [("2024: oops\n", "2024"), ("on: yes\n", "True"), ("no: 1\n", "False")],
        ids=["int", "yaml-true", "yaml-false"],
    )
    def test_a_non_string_top_level_key_is_refused(self, tmp_path: Path, body: str, key: str) -> None:
        """YAML 1.1 reads an unquoted `on`, `no` or `2024` as a bool or an int, and
        `TaskDefinition(**data)` then raises `TypeError` rather than a `ValidationError`."""
        bad = tmp_path / "keys.yaml"
        bad.write_text(body, encoding="utf-8")
        result = _compile([bad])
        assert isinstance(result, PlanErrors)
        assert result.errors[0].error == "TaskDefinitionError"
        assert key in result.errors[0].message

    def test_a_missing_dockerfile_is_refused_not_skipped(self, tmp_path: Path) -> None:
        task = write_task_yaml(
            tmp_path,
            "t",
            agent={"type": "claude-code"},
            sandbox={"driver": "docker", "docker": {"dockerfile_path": "absent.Dockerfile"}},
        )
        result = _compile([task])
        assert isinstance(result, PlanErrors)
        assert result.errors[0].error == "TaskDefinitionError"
        assert "absent.Dockerfile" in result.errors[0].message

    def test_a_refusal_at_load_loses_no_other_file(self, tmp_path: Path) -> None:
        """The refusal names the file that caused it, and only that file."""
        good = write_task_yaml(tmp_path, "good", agent={"type": "claude-code"})
        bad = write_task_yaml(tmp_path, "bad", agent={"type": "claude-code"}, agnet=1)
        result = _compile([good, bad])
        assert isinstance(result, PlanErrors)
        assert [e.task_file for e in result.errors] == [str(bad)]

    def test_a_resolution_failure_refuses_the_whole_plan(self, tmp_path: Path) -> None:
        """One file that fails to resolve refuses the plan; it is not a skipped task."""
        good = write_task_yaml(tmp_path, "good", agent={"type": "claude-code"})
        bad = write_task_yaml(tmp_path, "bad", agent={"type": "codex", "permission_mode": "acceptEdits"})
        result = _compile([good, bad], options=PlanOptions(strict=True))
        assert isinstance(result, PlanErrors)
        assert len(result.errors) == 1
        assert result.errors[0].error == "HarnessContractError"

    def test_no_task_of_a_failing_file_survives(self, tmp_path: Path) -> None:
        """A mid-file failure discards that file's whole fan-out, as a unit."""
        task = write_task_yaml(
            tmp_path,
            "suite",
            agent={"type": "codex", "permission_mode": "acceptEdits"},
            initial_prompt="do ${row.what}",
            dataset={"rows": [{"id": "r1", "what": "a"}, {"id": "r2", "what": "b"}]},
        )
        result = _compile([task], options=PlanOptions(strict=True))
        assert isinstance(result, PlanErrors)
        assert len(result.errors) == 1

    def test_a_missing_row_key_is_refused_not_a_traceback(self, tmp_path: Path) -> None:
        task = write_task_yaml(
            tmp_path,
            "suite",
            agent={"type": "claude-code"},
            initial_prompt="do ${row.missing}",
            dataset={"rows": [{"id": "r1", "missing": "a"}, {"id": "r2", "prompt": "b"}]},
        )
        result = _compile([task])
        assert isinstance(result, PlanErrors)
        [error] = result.errors
        assert (error.error, error.path, error.variant_id) == ("TaskResolutionError", "dataset", None)
        assert error.message.startswith("Dataset row 1 (id 'r2') for task 'suite': ${row.missing}: key not found")

    def test_a_dict_row_value_is_refused(self, tmp_path: Path) -> None:
        task = write_task_yaml(
            tmp_path,
            "suite",
            agent={"type": "claude-code"},
            initial_prompt="do ${row.what}",
            dataset={"rows": [{"id": "r1", "what": {"nested": "dict"}}]},
        )
        result = _compile([task])
        assert isinstance(result, PlanErrors)
        [error] = result.errors
        assert (error.error, error.path) == ("TaskResolutionError", "dataset")
        assert "Dataset row 0 (id 'r1')" in error.message
        assert "${row.what}: value must be a scalar" in error.message

    def test_identical_refusals_of_dataset_rows_are_reported_once(self, tmp_path: Path) -> None:
        task = write_task_yaml(
            tmp_path,
            "suite",
            agent={"type": "codex", "permission_mode": "acceptEdits", "allowed_tools": ["Bash"]},
            initial_prompt="do ${row.what}",
            dataset={"rows": [{"id": "r1", "what": "a"}, {"id": "r2", "what": "b"}, {"id": "r3", "what": "c"}]},
        )
        result = _compile([task], options=PlanOptions(strict=True))
        assert isinstance(result, PlanErrors)
        assert [e.path for e in result.errors] == ["agent.permission_mode", "agent.allowed_tools"]

    def test_every_variant_of_a_failing_task_reports(self, tmp_path: Path) -> None:
        experiment = ExperimentDefinition(
            experiment_id="exp",
            variants=[ExperimentVariant(variant_id="a"), ExperimentVariant(variant_id="b")],
        )
        bad = write_task_yaml(tmp_path, "bad", agent={"type": "codex", "permission_mode": "acceptEdits"})
        result = _compile([bad], experiment=experiment, options=PlanOptions(strict=True))
        assert isinstance(result, PlanErrors)
        assert {e.variant_id for e in result.errors} == {"a", "b"}

    def test_two_files_planning_the_same_replicate_are_refused(self, tmp_path: Path) -> None:
        one = tmp_path / "one"
        two = tmp_path / "two"
        one.mkdir()
        two.mkdir()
        a = write_task_yaml(one, "same", agent={"type": "claude-code"})
        b = write_task_yaml(two, "same", agent={"type": "claude-code"})
        result = _compile([a, b])
        assert isinstance(result, PlanErrors)
        assert result.errors[0].error == "ValueError"
        assert "Duplicate task IDs found" in result.errors[0].message
        assert f"  - 'same' (variant 'v', replicate 0): {a}, {b}" in result.errors[0].message

    def test_a_docker_task_on_a_host_without_posix_is_refused_at_plan(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(host, "POSIX", False)
        task = write_task_yaml(tmp_path, "t", agent={"type": "none"}, initial_prompt=None, sandbox={"driver": "docker"})
        result = _compile([task])
        assert isinstance(result, PlanErrors)
        (error,) = result.errors
        assert (error.error, error.path) == ("TaskResolutionError", "sandbox.driver")

    def test_simulation_replicates_are_not_duplicates(self, tmp_path: Path) -> None:
        """They legitimately share (task_id, variant_id) and differ only by replicate."""
        task = write_task_yaml(
            tmp_path,
            "t",
            agent={"type": "claude-code"},
            initial_prompt=None,
            simulation={"enabled": True, "persona": "u", "goal": "g", "n_trials": 3},
        )
        assert len(_plan(_compile([task])).tasks) == 3


_RECORD = PlanOptions(refusals_as_rows=True)
_CLAUDE = {"type": "claude-code"}
_READS_THE_TASK_DIR = [{"type": "run_command", "description": "d", "command": "python $TASK_DIR/check.py"}]
_NOT_UTF8 = b"task_id: \xff\xfe\n"
_UNBUILDABLE = {"invalid-date": "created: 2024-02-30\n", "too-long-integer": f"n: {'9' * 4301}\n"}
_TWO_VARIANTS = ExperimentDefinition(
    experiment_id="exp", variants=[ExperimentVariant(variant_id="a"), ExperimentVariant(variant_id="b")]
)


class TestRefusedFilesAsRows:
    """`run` and `execute` record a refused task file as unresolved entries (ADR 0014#run-records-refused-file)."""

    @staticmethod
    def _files(tmp_path: Path) -> tuple[Path, Path, Path]:
        """A good file, a file that fails its schema and a file that fails a resolved-task check."""
        return (
            write_task_yaml(tmp_path, "good", agent=_CLAUDE),
            write_task_yaml(tmp_path, "schema_bad", agent=_CLAUDE, agnet={}),
            write_task_yaml(tmp_path, "semantic_bad", agent=_CLAUDE, success_criteria=_READS_THE_TASK_DIR),
        )

    @staticmethod
    def _refused(plan: Plan) -> list[TaskPlan]:
        return [entry for entry in plan.tasks if entry.task is None]

    def test_a_refused_file_beside_a_good_one_is_an_unresolved_entry(self, tmp_path: Path) -> None:
        good, schema_bad, semantic_bad = self._files(tmp_path)
        plan = _plan(_compile([schema_bad, good, semantic_bad], options=_RECORD))
        assert [entry.source_file for entry in plan.tasks] == [str(schema_bad), str(good), str(semantic_bad)]
        assert plan.tasks[1].task is not None
        for entry in (plan.tasks[0], plan.tasks[2]):
            assert entry.task is None
            assert entry.load_error is not None
            assert entry.load_error.startswith(f"{entry.source_file} ")
            assert (entry.harness.kind, entry.key.replicate) == ("unknown", 0)
            assert entry.preservation is PreservationMode.NONE
        assert "TaskDefinitionError" in (plan.tasks[0].load_error or "")
        assert "TaskResolutionError" in (plan.tasks[2].load_error or "")

    @pytest.mark.parametrize(
        "extras",
        [{}, {"initial_prompt": "do ${row.n}", "dataset": {"rows": [{"id": f"r{n}", "n": str(n)} for n in range(3)]}}],
        ids=["plain", "dataset-of-3-rows"],
    )
    def test_the_row_text_is_the_plan_text(self, tmp_path: Path, extras: dict[str, Any]) -> None:
        good = write_task_yaml(tmp_path, "good", agent=_CLAUDE)
        bad = write_task_yaml(tmp_path, "bad", agent=_CLAUDE, success_criteria=_READS_THE_TASK_DIR, **extras)
        (entry,) = self._refused(_plan(_compile([good, bad], options=_RECORD)))
        assert entry.load_error == render_plan(_compile([bad])).rsplit("\n", 1)[0]

    def test_each_variant_gets_a_row_and_the_file_is_the_unit(self, tmp_path: Path) -> None:
        """Only variant ``b`` refuses the scripted file; variant ``a`` alone would plan it."""
        experiment = ExperimentDefinition(
            experiment_id="exp",
            variants=[
                ExperimentVariant(variant_id="a"),
                ExperimentVariant(variant_id="b", prompt_mutations=[{"type": "suffix", "content": "post"}]),
            ],
        )
        good = write_task_yaml(tmp_path, "good", agent=_CLAUDE)
        scripted = write_task_yaml(
            tmp_path, "scripted", agent=_CLAUDE, initial_prompt=None, simulation={"enabled": True, "turns": ["a"]}
        )
        plan = _plan(_compile([good, scripted], experiment=experiment, options=_RECORD))
        of_the_file = [entry for entry in plan.tasks if entry.source_file == str(scripted)]
        assert [(entry.key.variant_id, entry.task) for entry in of_the_file] == [("a", None), ("b", None)]
        assert all(f"{scripted} [b] ValueError: " in (entry.load_error or "") for entry in of_the_file)
        assert all("[a]" not in (entry.load_error or "") for entry in of_the_file)

    def test_the_default_still_refuses_the_plan(self, tmp_path: Path) -> None:
        good, schema_bad, semantic_bad = self._files(tmp_path)
        result = _compile([good, schema_bad, semantic_bad])
        assert isinstance(result, PlanErrors)
        assert [error.task_file for error in result.errors] == [str(schema_bad), str(semantic_bad)]

    def test_strict_refuses_more_files_the_same_way(self, tmp_path: Path) -> None:
        good = write_task_yaml(tmp_path, "good", agent=_CLAUDE)
        legacy = write_task_yaml(tmp_path, "legacy", agent=_CLAUDE, max_iterations=3)
        lenient = _plan(_compile([good, legacy], options=_RECORD))
        assert [(entry.source_file, entry.task is None) for entry in lenient.tasks] == [
            (str(good), False),
            (str(legacy), False),
        ]
        assert [ignored.path for ignored in lenient.tasks[1].ignored] == ["max_iterations"]
        strict = _plan(_compile([good, legacy], options=PlanOptions(strict=True, refusals_as_rows=True)))
        assert [(entry.source_file, entry.task is None) for entry in strict.tasks] == [
            (str(good), False),
            (str(legacy), True),
        ]

    @pytest.mark.parametrize(
        "duplicate", [False, True], ids=["every-file-refused", "a-duplicate-beside-a-refused-file"]
    )
    def test_what_still_refuses_the_plan(self, tmp_path: Path, duplicate: bool) -> None:
        _, schema_bad, semantic_bad = self._files(tmp_path)
        files = [schema_bad, semantic_bad]
        if duplicate:
            for directory in (tmp_path / "one", tmp_path / "two"):
                directory.mkdir()
                files.append(write_task_yaml(directory, "same", agent=_CLAUDE))
        result = _compile(files, options=_RECORD)
        assert isinstance(result, PlanErrors)
        expected = [str(schema_bad), str(semantic_bad), *([""] if duplicate else [])]
        assert [error.task_file for error in result.errors] == expected
        assert ("Duplicate task IDs found" in result.errors[-1].message) is duplicate

    def test_a_resolved_id_equal_to_a_refused_id_is_a_duplicate_refusal(self, tmp_path: Path) -> None:
        good, schema_bad, _ = self._files(tmp_path)
        (refused,) = self._refused(_plan(_compile([good, schema_bad], options=_RECORD)))
        twin_dir = tmp_path / "twin"
        twin_dir.mkdir()
        twin = write_task_yaml(twin_dir, refused.key.task_id, agent=_CLAUDE)
        result = _compile([good, schema_bad, twin], options=_RECORD)
        assert isinstance(result, PlanErrors)
        assert [error.task_file for error in result.errors] == [str(schema_bad), ""]
        assert refused.key.task_id in result.errors[-1].message

    @pytest.mark.parametrize(
        ("own_id", "base"),
        [
            ("con", "con"),
            ("a/../b", "a____b"),
            ("x.", "x_"),
            ("variant.json", "variant_json"),
            ("fine_id", "fine_id"),
            ("y" * 100, "y" * 64),
            (None, "x_y"),
        ],
        ids=["device-name", "climbs", "trailing-dot", "variant-file", "fine", "long", "unreadable-dotted-stem"],
    )
    def test_the_refused_id_is_a_portable_name(self, tmp_path: Path, own_id: str | None, base: str) -> None:
        bad = tmp_path / ("x.y.yaml" if own_id is None else "bad.yaml")
        if own_id is None:
            bad.write_bytes(_NOT_UTF8)
        else:
            bad.write_text(yaml.dump({"task_id": own_id, "agnet": {}}), encoding="utf-8")
        plan = _plan(_compile([write_task_yaml(tmp_path, "good", agent=_CLAUDE), bad], options=_RECORD))
        (entry,) = self._refused(plan)
        assert re.fullmatch(r"[A-Za-z0-9_-]+-[0-9a-f]{8}", entry.key.task_id)
        assert entry.key.task_id.rsplit("-", 1)[0] == base
        refuse_reserved_names(plan)

    def test_two_refused_files_of_one_name_in_two_folders_get_two_ids(self, tmp_path: Path) -> None:
        refused: list[Path] = []
        for directory in (tmp_path / "one", tmp_path / "two"):
            directory.mkdir()
            refused.append(write_task_yaml(directory, "task", agent=_CLAUDE, agnet={}))
        plan = _plan(_compile([write_task_yaml(tmp_path, "good", agent=_CLAUDE), *refused], options=_RECORD))
        ids = [entry.key.task_id for entry in self._refused(plan)]
        assert len(ids) == 2
        assert ids[0] != ids[1]

    def test_a_tag_filtered_and_a_skipped_file_add_no_row(self, tmp_path: Path) -> None:
        good = write_task_yaml(tmp_path, "good", agent=_CLAUDE, tags=["keep"])
        refused = write_task_yaml(
            tmp_path, "refused", agent=_CLAUDE, tags=["keep"], success_criteria=_READS_THE_TASK_DIR
        )
        dropped = write_task_yaml(tmp_path, "dropped", agent=_CLAUDE, tags=["other"], agnet={})
        skipped = write_task_yaml(tmp_path, "skipped", agent=_CLAUDE, tags=["keep"], skip=True)
        options = PlanOptions(include_tags=frozenset({"keep"}), refusals_as_rows=True)
        plan = _plan(_compile([good, refused, dropped, skipped], options=options))
        assert [entry.source_file for entry in self._refused(plan)] == [str(refused)]
        assert [entry.path for entry in plan.skipped] == [str(skipped)]

    def test_an_unreadable_file_in_a_tags_run_is_a_refused_row(self, tmp_path: Path) -> None:
        good = write_task_yaml(tmp_path, "good", agent=_CLAUDE, tags=["keep"])
        unreadable = tmp_path / "unreadable.yaml"
        unreadable.write_bytes(_NOT_UTF8)
        options = PlanOptions(include_tags=frozenset({"keep"}), refusals_as_rows=True)
        plan = _plan(_compile([good, unreadable], options=options))
        assert [entry.source_file for entry in self._refused(plan)] == [str(unreadable)]

    @pytest.mark.parametrize("text", list(_UNBUILDABLE.values()), ids=list(_UNBUILDABLE))
    def test_a_file_whose_yaml_cannot_be_built_is_a_refused_row_named_by_its_stem(
        self, tmp_path: Path, text: str
    ) -> None:
        good = write_task_yaml(tmp_path, "good", agent=_CLAUDE)
        unbuildable = tmp_path / "unbuildable.yaml"
        unbuildable.write_text(text, encoding="utf-8")
        (entry,) = self._refused(_plan(_compile([good, unbuildable], options=_RECORD)))
        assert entry.source_file == str(unbuildable)
        assert entry.key.task_id.rsplit("-", 1)[0] == "unbuildable"

    def test_a_file_whose_yaml_cannot_be_built_in_a_tags_run_is_a_refused_row(self, tmp_path: Path) -> None:
        good = write_task_yaml(tmp_path, "good", agent=_CLAUDE, tags=["keep"])
        unbuildable = tmp_path / "unbuildable.yaml"
        unbuildable.write_text(f"tags: [keep]\n{_UNBUILDABLE['invalid-date']}", encoding="utf-8")
        options = PlanOptions(include_tags=frozenset({"keep"}), refusals_as_rows=True)
        plan = _plan(_compile([good, unbuildable], options=options))
        assert [entry.source_file for entry in self._refused(plan)] == [str(unbuildable)]

    def test_a_refused_entry_carries_the_files_authored_tags(self, tmp_path: Path) -> None:
        good = write_task_yaml(tmp_path, "good", agent=_CLAUDE, tags=["keep"])
        refused = write_task_yaml(
            tmp_path, "refused", agent=_CLAUDE, tags=["keep"], success_criteria=_READS_THE_TASK_DIR
        )
        (entry,) = self._refused(_plan(_compile([good, refused], options=_RECORD)))
        assert entry.row_tags == ["keep"]

    def test_a_file_listed_twice_is_one_refused_file(self, tmp_path: Path) -> None:
        good, schema_bad, _ = self._files(tmp_path)
        options = PlanOptions(cwd=tmp_path, refusals_as_rows=True)
        plan = _plan(_compile([good, schema_bad, Path("schema_bad.yaml")], experiment=_TWO_VARIANTS, options=options))
        assert [entry.key.variant_id for entry in self._refused(plan)] == ["a", "b"]


class TestEveryFailingCheckIsReported:
    def test_two_failing_checks_are_two_plan_errors(self, tmp_path: Path) -> None:
        task = write_task_yaml(
            tmp_path,
            "t",
            agent={"type": "claude-code", "ignore_patterns": ["*.log"]},
            success_criteria=[{"type": "cli_called", "description": "c", "verb": "deploy", "max_count": 1}],
        )
        result = _compile([task])
        assert isinstance(result, PlanErrors)
        assert [(e.error, e.path, e.layer) for e in result.errors] == [
            ("TaskResolutionError", "success_criteria[0]", None),
            ("TaskResolutionError", "agent.ignore_patterns", "task"),
        ]
        rendered = render_plan(result)
        assert all(e.message in rendered for e in result.errors)
        assert "2 error(s)" in rendered

    @pytest.mark.parametrize("strict", [False, True])
    def test_an_unregistered_kind_is_refused_by_the_merge_before_the_pass(self, tmp_path: Path, strict: bool) -> None:
        """The pass sees an unregistered kind only from a direct caller; the plan refuses it earlier."""
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"})
        result = _compile([task], options=PlanOptions(agent_type="vanishing", strict=strict))
        assert isinstance(result, PlanErrors)
        assert [(e.error, e.message.split(";")[0]) for e in result.errors] == [
            ("ValueError", "unknown agent type 'vanishing'")
        ]

    def test_an_unregistered_kind_is_named_before_a_field_only_it_would_declare(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"})
        variant = ExperimentVariant(variant_id="v", agent={"type": "vanishing", "made_up_field": 1})
        result = _compile([task], experiment=ExperimentDefinition(experiment_id="exp", variants=[variant]))
        assert isinstance(result, PlanErrors)
        assert [(e.error, e.message.split(";")[0]) for e in result.errors] == [
            ("ValueError", "unknown agent type 'vanishing'")
        ]
        assert "the extras are" in result.errors[0].message

    def test_a_list_kind_is_a_plan_error_not_an_escaping_type_error(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"})
        variant = ExperimentVariant(variant_id="v", agent={"type": ["codex"]})
        result = _compile([task], experiment=ExperimentDefinition(experiment_id="exp", variants=[variant]))
        assert isinstance(result, PlanErrors)
        assert [e.error for e in result.errors] == ["ValueError"]


class TestLegacyKeys:
    def test_a_legacy_key_is_ignored_and_recorded(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"}, max_iterations=2)
        (entry,) = _plan(_compile([task])).tasks
        assert entry.ignored == [
            IgnoredInput(path="max_iterations", value=2, layer="task", reason=legacy_key_reason("max_iterations"))
        ]

    def test_a_null_legacy_key_is_recorded_with_its_null(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"}, llm_reviewer=None)
        (entry,) = _plan(_compile([task])).tasks
        assert [(i.path, i.value) for i in entry.ignored] == [("llm_reviewer", None)]

    def test_strict_refuses_a_legacy_key(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"}, max_iterations=2)
        result = _compile([task], options=PlanOptions(strict=True))
        assert isinstance(result, PlanErrors)
        (error,) = result.errors
        assert error.error == "TaskDefinitionError"
        assert error.variant_id is None
        assert legacy_key_reason("max_iterations") in error.message
        assert "--strict" in error.message

    def test_strict_names_both_legacy_keys_in_one_refusal(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"}, max_iterations=2, llm_reviewer=None)
        result = _compile([task], options=PlanOptions(strict=True))
        assert isinstance(result, PlanErrors)
        (error,) = result.errors
        reasons = f"{legacy_key_reason('max_iterations')} {legacy_key_reason('llm_reviewer')}"
        assert error.message.endswith(f": {reasons} Remove them, or run without --strict to ignore them.")

    def test_every_row_of_a_dataset_carries_the_entry(self, tmp_path: Path) -> None:
        task = write_task_yaml(
            tmp_path,
            "suite",
            agent={"type": "claude-code"},
            initial_prompt="do ${row.what}",
            dataset={"rows": [{"id": "r1", "what": "a"}, {"id": "r2", "what": "b"}, {"id": "r3", "what": "c"}]},
            max_iterations=2,
        )
        result = _plan(_compile([task]))
        assert len(result.tasks) == 3
        assert all([i.path for i in entry.ignored] == ["max_iterations"] for entry in result.tasks)

    def test_a_task_without_a_legacy_key_ignores_nothing(self, tmp_path: Path) -> None:
        (entry,) = _plan(_compile([write_task_yaml(tmp_path, "t", agent={"type": "claude-code"})])).tasks
        assert entry.ignored == []


class TestUnhonouredFields:
    def test_an_unsupported_field_is_ignored_and_recorded(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "codex", "permission_mode": "acceptEdits"})
        (entry,) = _plan(_compile([task])).tasks
        (ignored,) = entry.ignored
        assert (ignored.path, ignored.value, ignored.layer) == ("agent.permission_mode", "acceptEdits", "task")
        assert ignored.reason.startswith("agent.permission_mode is set but the 'codex' harness does not support it")
        assert "agent.permission_mode" not in entry.lineage
        assert entry.task is not None
        assert entry.task.agent is not None
        assert "permission_mode" not in entry.task.agent.model_fields_set

    def test_a_model_turn_limit_is_ignored_with_its_layer(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "none"}, run_limits={"max_turns": 3}, initial_prompt=None)
        (entry,) = _plan(_compile([task])).tasks
        assert [(i.path, i.value, i.layer) for i in entry.ignored] == [("run_limits.max_turns", 3, "task")]
        assert "run_limits.max_turns" not in entry.lineage
        assert entry.task is not None
        assert entry.task.run_limits is not None
        assert entry.task.run_limits.model_fields_set == set()

    def test_a_model_turn_limit_the_experiment_defaults_set_names_that_layer(self, tmp_path: Path) -> None:
        experiment = ExperimentDefinition(
            experiment_id="exp",
            defaults=ExperimentDefaults(run_limits={"max_turns": 200}),
            variants=[ExperimentVariant(variant_id="v")],
        )
        task = write_task_yaml(tmp_path, "t", agent={"type": "none"}, initial_prompt=None)
        (entry,) = _plan(_compile([task], experiment=experiment)).tasks
        assert [(i.path, i.value, i.layer) for i in entry.ignored] == [
            ("run_limits.max_turns", 200, "experiment-defaults")
        ]
        assert not any(key.startswith("run_limits.max_turns") for key in entry.lineage)

    def test_a_model_turn_limit_is_refused_under_strict(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "none"}, run_limits={"max_turns": 3}, initial_prompt=None)
        result = _compile([task], options=PlanOptions(strict=True))
        assert isinstance(result, PlanErrors)
        assert "per-response turn boundary" in result.errors[0].message

    def test_an_ungranted_entry_is_ignored_and_the_list_keeps_its_layer(self, tmp_path: Path) -> None:
        agent = {"type": "antigravity", "allowed_tools": ["Agent", "Read"]}
        (entry,) = _plan(_compile([write_task_yaml(tmp_path, "t", agent=agent)])).tasks
        assert [(i.path, i.value, i.layer) for i in entry.ignored] == [("agent.allowed_tools.Agent", "Agent", "task")]
        assert entry.lineage["agent.allowed_tools"].source == "task"
        assert entry.task is not None
        assert entry.task.agent is not None
        assert entry.task.agent.allowed_tools == ["Read"]

    def test_an_ungranted_entry_is_refused_under_strict(self, tmp_path: Path) -> None:
        agent = {"type": "antigravity", "allowed_tools": ["Agent", "Read"]}
        result = _compile([write_task_yaml(tmp_path, "t", agent=agent)], options=PlanOptions(strict=True))
        assert isinstance(result, PlanErrors)
        (error,) = result.errors
        assert (error.path, error.layer) == ("agent.allowed_tools", "task")
        assert "cannot grant" in error.message

    def test_a_field_the_experiment_defaults_set_names_that_layer(self, tmp_path: Path) -> None:
        experiment = ExperimentDefinition(
            experiment_id="exp",
            defaults=ExperimentDefaults(agent={"permission_mode": "acceptEdits"}),
            variants=[ExperimentVariant(variant_id="v")],
        )
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"})
        result = _compile([task], experiment=experiment, options=PlanOptions(agent_type="codex"))
        (entry,) = _plan(result).tasks
        assert [(i.path, i.layer) for i in entry.ignored] == [("agent.permission_mode", "experiment-defaults")]

    def test_a_variant_system_prompt_is_ignored_with_its_layer(self, tmp_path: Path) -> None:
        experiment = ExperimentDefinition(
            experiment_id="exp",
            variants=[ExperimentVariant(variant_id="v", agent={"system_prompt": "be terse"})],
        )
        task = write_task_yaml(tmp_path, "t", agent={"type": "delegate"})
        result = _compile([task], experiment=experiment)
        (entry,) = _plan(result).tasks
        assert [(i.path, i.value, i.layer) for i in entry.ignored] == [("agent.system_prompt", "be terse", "variant")]
        assert "agent.system_prompt" not in entry.lineage

    def test_several_drops_keep_their_order_and_all_leave_the_lineage(self, tmp_path: Path) -> None:
        agent = {
            "type": "codex",
            "permission_mode": "acceptEdits",
            "allowed_tools": ["Bash"],
            "disallowed_tools": ["Write"],
        }
        (entry,) = _plan(_compile([write_task_yaml(tmp_path, "t", agent=agent)])).tasks
        paths = ["agent.permission_mode", "agent.allowed_tools", "agent.disallowed_tools"]
        assert [i.path for i in entry.ignored] == paths
        assert [i.value for i in entry.ignored] == ["acceptEdits", ["Bash"], ["Write"]]
        assert not set(paths) & set(entry.lineage)

    def test_a_dropped_plugin_is_never_scanned(self, tmp_path: Path) -> None:
        """Before the drop, the plugin check refused a path that does not exist."""
        agent = {"type": "none", "plugins": [{"type": "local", "path": str(tmp_path / "absent")}]}
        (entry,) = _plan(_compile([write_task_yaml(tmp_path, "t", agent=agent, initial_prompt=None)])).tasks
        assert [i.path for i in entry.ignored] == ["agent.plugins"]
        assert entry.staged_plugins is None

    def test_a_cli_system_prompt_names_the_cli_layer(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "delegate"})
        options = PlanOptions(overrides={"agent.system_prompt": "be terse"}, cwd=tmp_path)
        (entry,) = _plan(_compile([task], options=options)).tasks
        assert [(i.path, i.value, i.layer) for i in entry.ignored] == [("agent.system_prompt", "be terse", "cli")]
        assert "agent.system_prompt" not in entry.lineage

    def test_strict_refuses_it_as_before(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "codex", "permission_mode": "acceptEdits"})
        result = _compile([task], options=PlanOptions(strict=True))
        assert isinstance(result, PlanErrors)
        assert [(e.error, e.path) for e in result.errors] == [("HarnessContractError", "agent.permission_mode")]

    def test_another_contract_violation_still_refuses(self, tmp_path: Path) -> None:
        task = write_task_yaml(
            tmp_path,
            "t",
            agent={"type": "opencode", "model": "nope/nope", "permission_mode": "acceptEdits"},
            run_limits={"max_usd": 1},
        )
        result = _compile([task])
        assert isinstance(result, PlanErrors)
        assert [(e.path, e.layer) for e in result.errors] == [("run_limits.max_usd", "task")]


class TestTheUnsetPermissionMode:
    """What a plan records for a ``permission_mode`` no layer set, or one lenient mode drops."""

    @staticmethod
    def _mode(result: Plan | PlanErrors) -> PermissionMode | None:
        (entry,) = _plan(result).tasks
        assert entry.task is not None
        assert entry.task.agent is not None
        return entry.task.agent.permission_mode

    @pytest.mark.parametrize("strict", [False, True], ids=["lenient", "strict"])
    @pytest.mark.parametrize("kind", ["pi", "opencode", "antigravity"])
    def test_a_kind_with_modes_accepts_all(self, tmp_path: Path, kind: str, strict: bool) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": kind})
        result = _compile([task], options=PlanOptions(strict=strict))
        assert self._mode(result) is PermissionMode.BYPASS_PERMISSIONS

    @pytest.mark.parametrize("strict", [False, True], ids=["lenient", "strict"])
    @pytest.mark.parametrize("kind", ["codex", "delegate"])
    def test_a_kind_without_modes_records_none(self, tmp_path: Path, kind: str, strict: bool) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": kind})
        assert self._mode(_compile([task], options=PlanOptions(strict=strict))) is None

    def test_the_agentless_kind_records_none(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "none"}, initial_prompt=None)
        assert self._mode(_compile([task])) is None

    def test_a_dropped_mode_falls_back_to_the_kind_default(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "pi", "permission_mode": "acceptEdits"})
        result = _compile([task])
        assert self._mode(result) is PermissionMode.BYPASS_PERMISSIONS
        (entry,) = _plan(result).tasks
        assert [(i.path, i.value) for i in entry.ignored] == [("agent.permission_mode", "acceptEdits")]

    def test_an_explicit_null_on_pi_is_honoured_in_strict_mode(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "pi", "permission_mode": None})
        result = _compile([task], options=PlanOptions(strict=True))
        assert self._mode(result) is PermissionMode.BYPASS_PERMISSIONS

    def test_an_explicit_null_on_codex_is_not_refused(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "codex", "permission_mode": None})
        assert self._mode(_compile([task], options=PlanOptions(strict=True))) is None

    @pytest.mark.parametrize("strict", [False, True], ids=["lenient", "strict"])
    def test_an_untyped_null_is_unset_on_the_variant_kind(self, tmp_path: Path, strict: bool) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"permission_mode": None})
        experiment = ExperimentDefinition(
            experiment_id="exp", variants=[ExperimentVariant(variant_id="v", agent={"type": "codex"})]
        )
        result = _compile([task], experiment=experiment, options=PlanOptions(strict=strict))
        assert self._mode(result) is None
        (entry,) = _plan(result).tasks
        assert entry.ignored == []
        assert "agent.permission_mode" not in entry.lineage

    @pytest.mark.parametrize("mode", [None, "absent"], ids=["null", "absent"])
    def test_a_claude_task_through_the_default_experiment_gets_bypass_permissions(
        self, tmp_path: Path, mode: str | None
    ) -> None:
        default = load_experiment(REPO / "experiments" / "default.yaml", environ={})
        agent: dict[str, Any] = (
            {"type": "claude-code"} if mode == "absent" else {"type": "claude-code", "permission_mode": None}
        )
        task = write_task_yaml(tmp_path, "t", agent=agent)
        result = compile_plan(
            [task],
            experiment=default,
            default_experiment=default,
            options=PlanOptions(),
            settings=_SETTINGS,
            run_id="run-1",
            created_at=_CREATED_AT,
        )
        assert self._mode(result) is PermissionMode.BYPASS_PERMISSIONS

    def test_a_task_null_keeps_the_experiment_defaults_mode(self, tmp_path: Path) -> None:
        """A task's ``permission_mode: null`` is unset, so a lower layer's value applies."""
        experiment = ExperimentDefinition(
            experiment_id="exp",
            defaults=ExperimentDefaults(agent={"permission_mode": "plan"}),
            variants=[ExperimentVariant(variant_id="v")],
        )
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code", "permission_mode": None})
        assert self._mode(_compile([task], experiment=experiment)) is PermissionMode.PLAN

    def test_a_variant_null_keeps_the_tasks_mode(self, tmp_path: Path) -> None:
        """A ``null`` in a variant is unset too: it never turns ``plan`` into bypass."""
        experiment = ExperimentDefinition(
            experiment_id="exp", variants=[ExperimentVariant(variant_id="v", agent={"permission_mode": None})]
        )
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code", "permission_mode": "plan"})
        result = _compile([task], experiment=experiment)
        assert self._mode(result) is PermissionMode.PLAN
        (entry,) = _plan(result).tasks
        assert entry.lineage["agent.permission_mode"].source == "task"

    def test_an_override_null_keeps_the_tasks_mode(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code", "permission_mode": "plan"})
        result = _compile([task], options=PlanOptions(overrides={"agent.permission_mode": None}, cwd=tmp_path))
        assert self._mode(result) is PermissionMode.PLAN
        (entry,) = _plan(result).tasks
        assert entry.lineage["agent.permission_mode"].source == "task"


class TestTagFilter:
    def _tasks(self, tmp_path: Path) -> list[Path]:
        return [
            write_task_yaml(tmp_path, "smoke", agent={"type": "claude-code"}, tags=["smoke"]),
            write_task_yaml(tmp_path, "slow", agent={"type": "claude-code"}, tags=["slow"]),
        ]

    def test_include_keeps_only_the_matching(self, tmp_path: Path) -> None:
        result = _plan(_compile(self._tasks(tmp_path), options=PlanOptions(include_tags=frozenset({"smoke"}))))
        assert [t.key.task_id for t in result.tasks] == ["smoke"]

    def test_exclude_drops_the_matching(self, tmp_path: Path) -> None:
        result = _plan(_compile(self._tasks(tmp_path), options=PlanOptions(exclude_tags=frozenset({"slow"}))))
        assert [t.key.task_id for t in result.tasks] == ["smoke"]

    def test_exclude_beats_include(self, tmp_path: Path) -> None:
        options = PlanOptions(include_tags=frozenset({"smoke"}), exclude_tags=frozenset({"smoke"}))
        assert _plan(_compile(self._tasks(tmp_path), options=options)).tasks == []

    def _with_invalid(self, tmp_path: Path, **fields: object) -> list[Path]:
        return [*self._tasks(tmp_path), write_task_yaml(tmp_path, "bad", **fields)]

    def test_a_filtered_out_task_that_fails_resolution_does_not_refuse_the_plan(self, tmp_path: Path) -> None:
        tasks = self._with_invalid(tmp_path, tags=["slow"], agent={"type": "codex", "permission_mode": "acceptEdits"})
        assert isinstance(_compile(tasks, options=PlanOptions(strict=True)), PlanErrors)
        result = _plan(_compile(tasks, options=PlanOptions(include_tags=frozenset({"smoke"}), strict=True)))
        assert [t.key.task_id for t in result.tasks] == ["smoke"]
        assert result.skipped == []

    def test_a_filtered_out_file_that_fails_its_schema_does_not_refuse_the_plan(self, tmp_path: Path) -> None:
        tasks = self._with_invalid(tmp_path, tags=["slow"], agent={"type": "claude-code"}, agnet={})
        result = _plan(_compile(tasks, options=PlanOptions(include_tags=frozenset({"smoke"}))))
        assert [t.key.task_id for t in result.tasks] == ["smoke"]

    def test_an_excluded_invalid_task_does_not_refuse_the_plan(self, tmp_path: Path) -> None:
        tasks = self._with_invalid(tmp_path, tags=["slow"], agent={"type": "claude-code"}, agnet={})
        result = _plan(_compile(tasks, options=PlanOptions(exclude_tags=frozenset({"slow"}))))
        assert [t.key.task_id for t in result.tasks] == ["smoke"]

    def test_an_included_invalid_task_still_refuses(self, tmp_path: Path) -> None:
        tasks = self._with_invalid(tmp_path, tags=["smoke"], agent={"type": "claude-code"}, agnet={})
        result = _compile(tasks, options=PlanOptions(include_tags=frozenset({"smoke"})))
        assert isinstance(result, PlanErrors)
        assert [e.error for e in result.errors] == ["TaskDefinitionError"]

    def test_without_a_filter_every_invalid_file_still_refuses(self, tmp_path: Path) -> None:
        tasks = [
            *self._with_invalid(tmp_path, tags=["slow"], agent={"type": "claude-code"}, agnet={}),
            write_task_yaml(tmp_path, "worse", tags=["smoke"], agent={"type": "claude-code"}, agnet={}),
        ]
        result = _compile(tasks)
        assert isinstance(result, PlanErrors)
        assert len(result.errors) == 2

    def test_a_file_whose_tags_are_not_a_list_is_still_validated(self, tmp_path: Path) -> None:
        bad = write_task_yaml(tmp_path, "bad", tags="slow", agent={"type": "claude-code"})
        assert isinstance(_compile([bad], options=PlanOptions(exclude_tags=frozenset({"slow"}))), PlanErrors)

    def test_a_yaml_set_of_tags_is_dropped_by_exclude_before_validation(self, tmp_path: Path) -> None:
        bad = write_task_yaml(tmp_path, "bad", agent={"type": "claude-code"}, agnet={})
        bad.write_text(bad.read_text(encoding="utf-8") + "tags: !!set {slow: null}\n", encoding="utf-8")
        result = _plan(_compile([*self._tasks(tmp_path), bad], options=PlanOptions(exclude_tags=frozenset({"slow"}))))
        assert [t.key.task_id for t in result.tasks] == ["smoke"]

    def test_a_file_with_no_tags_is_filtered_out_by_include(self, tmp_path: Path) -> None:
        tasks = self._with_invalid(tmp_path, agent={"type": "claude-code"}, agnet={})
        result = _plan(_compile(tasks, options=PlanOptions(include_tags=frozenset({"smoke"}))))
        assert [t.key.task_id for t in result.tasks] == ["smoke"]

    def test_a_filtered_out_skip_task_is_not_listed_as_skipped(self, tmp_path: Path) -> None:
        tasks = self._with_invalid(tmp_path, tags=["slow"], agent={"type": "claude-code"}, skip=True)
        result = _plan(_compile(tasks, options=PlanOptions(exclude_tags=frozenset({"slow"}))))
        assert result.skipped == []

    def test_a_yaml_error_file_is_still_refused_under_a_filter(self, tmp_path: Path) -> None:
        """Its tags cannot be read, so the filter keeps it, and its syntax error refuses the plan."""
        bad = tmp_path / "bad.yaml"
        bad.write_text("task_id: [unclosed\n", encoding="utf-8")
        result = _compile([*self._tasks(tmp_path), bad], options=PlanOptions(include_tags=frozenset({"smoke"})))
        assert isinstance(result, PlanErrors)
        assert [error.task_file for error in result.errors] == [str(bad)]


class TestPluginTreesAreReadOnce:
    """One compile reads each plugin tree once, and the plan it builds is unchanged."""

    _TWO_VARIANTS = ExperimentDefinition(
        experiment_id="exp", variants=[ExperimentVariant(variant_id="a"), ExperimentVariant(variant_id="b")]
    )

    @staticmethod
    def _dataset_task(tmp_path: Path, root: Path) -> Path:
        return write_task_yaml(
            tmp_path,
            "suite",
            agent={"type": "claude-code", "plugins": [{"type": "local", "path": str(root)}]},
            initial_prompt="do ${row.what}",
            dataset={"rows": [{"id": f"r{index}", "what": str(index)} for index in range(5)]},
        )

    def test_a_dataset_task_digests_each_skill_once(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        task = self._dataset_task(tmp_path, plugin_root(tmp_path, "alpha", "beta"))
        calls = 0
        original = plugins_module.digest_tree

        def counting(*args: Any, **kwargs: Any) -> str:
            nonlocal calls
            calls += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(plugins_module, "digest_tree", counting)
        result = _plan(_compile([task], experiment=self._TWO_VARIANTS))
        assert len(result.tasks) == 10
        assert calls == 2

    def test_the_memo_does_not_change_the_plan(self, tmp_path: Path) -> None:
        root = plugin_root(tmp_path, "alpha", "beta")
        result = _plan(_compile([self._dataset_task(tmp_path, root)], experiment=self._TWO_VARIANTS))
        for entry in result.tasks:
            assert entry.task.agent is not None
            plugins = entry.task.agent.plugins or []
            skills = scan_plugin_skills(plugins, environ={})
            expected = StagedPlugins(
                sources=plugin_sources(plugins, environ={}),
                skills_offered=sorted(skills),
                digests=PluginReads().digests(skills),
            )
            assert entry.staged_plugins == expected

    def test_a_second_compile_sees_an_edited_skill(self, tmp_path: Path) -> None:
        root = plugin_root(tmp_path, "alpha", "beta")
        task = self._dataset_task(tmp_path, root)
        before = _plan(_compile([task])).tasks[0].staged_plugins
        edited = "---\nname: alpha\ndescription: new\n---\n"
        (root / "skills" / "alpha" / "SKILL.md").write_text(edited, encoding="utf-8")
        after = _plan(_compile([task])).tasks[0].staged_plugins
        assert before is not None
        assert after is not None
        assert before.digests["alpha"] != after.digests["alpha"]
        assert before.digests["beta"] == after.digests["beta"]


class TestValidationRunsOnce:
    """Resolution is paid for once per task x variant, not once per replicate."""

    def test_the_checks_and_the_re_validation_each_run_once_per_task_and_variant(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        checks_calls = 0
        validate_calls = 0
        original_checks = checks_module.validate_resolved_task
        original_validate = ResolvedTask.model_validate

        def counting_checks(*args: Any, **kwargs: Any) -> tuple[type[Harness], Routes]:
            nonlocal checks_calls
            checks_calls += 1
            return original_checks(*args, **kwargs)

        def counting_validate(*args: Any, **kwargs: Any) -> TaskDefinition:
            nonlocal validate_calls
            validate_calls += 1
            return original_validate(*args, **kwargs)

        monkeypatch.setattr("coder_eval.resolve.plan.validate_resolved_task", counting_checks)
        monkeypatch.setattr(ResolvedTask, "model_validate", counting_validate)

        experiment = ExperimentDefinition(
            experiment_id="exp",
            defaults=ExperimentDefaults(repeats=2),
            variants=[ExperimentVariant(variant_id="a"), ExperimentVariant(variant_id="b")],
        )
        files = [
            write_task_yaml(tmp_path, "one", agent={"type": "claude-code"}),
            write_task_yaml(tmp_path, "two", agent={"type": "claude-code"}),
        ]
        result = _plan(_compile(files, experiment=experiment))

        # Two files x two variants x two repeats is eight replicates, but only four resolutions.
        assert len(result.tasks) == 8
        assert checks_calls == 4
        assert validate_calls == 4


class TestTheStoreRoundTrip:
    def test_a_compiled_plan_reads_back_equal(self, tmp_path: Path) -> None:
        """Through a **fresh** store, so the JSON is actually parsed.

        The writing store memoises what it wrote, so reading through it would compare an object
        with itself and prove nothing about the bytes on disk.
        """
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"})
        result = _plan(_compile([task]))
        RunStore(tmp_path / "run", redactor=Redactor()).write_plan(result)
        assert RunStore(tmp_path / "run", redactor=Redactor()).read_plan() == result

    def test_the_rendering_survives_the_round_trip(self, tmp_path: Path) -> None:
        """`model_fields_set` does not survive JSON, so nothing the plan prints may depend on it.

        A `codex` task is the sharp case: a full-dump re-validation marks `permission_mode` set,
        which the contract line would then report as unsupported.
        """
        task = write_task_yaml(tmp_path, "t", agent={"type": "codex"})
        result = _plan(_compile([task]))
        RunStore(tmp_path / "run", redactor=Redactor()).write_plan(result)
        reread = RunStore(tmp_path / "run", redactor=Redactor()).read_plan()

        def probe(executable: str) -> HostCli:
            return HostCli(path=f"/usr/bin/{executable}", version="0.0.0")

        assert render_plan(reread, probe=probe) == render_plan(result, probe=probe)

    @pytest.mark.parametrize("limits", [{}, {"timeout": 60}], ids=["unset", "set"])
    def test_the_limits_warning_survives_the_round_trip(self, tmp_path: Path, limits: dict[str, int]) -> None:
        """arch#values-limits: the warning reads `is not None`, so a plan read back prints the same lines."""
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"}, sandbox={"limits": limits})
        result = _plan(_compile([task]))
        RunStore(tmp_path / "run", redactor=Redactor()).write_plan(result)
        reread = RunStore(tmp_path / "run", redactor=Redactor()).read_plan()
        assert reread.tasks[0].task is not None
        assert result.tasks[0].task is not None
        warned = limits_warnings(reread.tasks[0].task)
        assert warned == limits_warnings(result.tasks[0].task)
        assert warned == ((LIMITS_TIMEOUT_WARNING,) if limits else ())

    def test_the_read_back_plan_still_passes_the_contract_check(self, tmp_path: Path) -> None:
        """The pipeline reads `plan.json`; the checks must mean the same thing there."""
        task = write_task_yaml(tmp_path, "t", agent={"type": "pi"})
        result = _plan(_compile([task]))
        RunStore(tmp_path / "run", redactor=Redactor()).write_plan(result)
        reread = RunStore(tmp_path / "run", redactor=Redactor()).read_plan()
        assert reread.tasks[0].task is not None
        # The read-back task has every field marked set, so the check must not read that fact
        # to decide what a layer asked for.
        assert "permission_mode" in reread.tasks[0].task.agent.model_fields_set  # type: ignore[union-attr]
        assert "agent.permission_mode" not in reread.tasks[0].lineage


class TestNoCredentialReachesThePlan:
    """A plan is written to disk, printed, and pasted into a ticket. No secret may ride along."""

    _SECRETS: ClassVar[dict[str, str]] = {
        "anthropic_api_key": "SENTINEL-ANTHROPIC-KEY",
        "aws_bearer_token_bedrock": "SENTINEL-BEDROCK-TOKEN",
        "litellm_auth_token": "SENTINEL-LITELLM-TOKEN",
        "telemetry_connection_string": "SENTINEL-TELEMETRY",
    }

    def _settings(self) -> Settings:
        return Settings(
            api_backend=ApiBackend.BEDROCK,
            aws_region="eu-north-1",
            bedrock_model="claude-sonnet-4-6",
            litellm_base_url="http://gateway:4000",
            litellm_model="gw/m",
            **self._SECRETS,  # type: ignore[arg-type]
        )

    def _judging_task(self, tmp_path: Path) -> Path:
        return write_task_yaml(
            tmp_path,
            "judged",
            agent={"type": "claude-code"},
            success_criteria=[{"type": "llm_judge", "description": "j", "prompt": "Is it good?"}],
        )

    def test_no_secret_reaches_the_plan_record(self, tmp_path: Path) -> None:
        result = _plan(_compile([self._judging_task(tmp_path)], settings=self._settings()))
        serialised = result.model_dump_json()
        assert [name for name, value in self._SECRETS.items() if value in serialised] == []

    def test_the_routes_are_still_resolved_from_those_settings(self, tmp_path: Path) -> None:
        """The previous test would pass vacuously if no route had been built at all."""
        result = _plan(_compile([self._judging_task(tmp_path)], settings=self._settings()))
        routes = result.tasks[0].routes
        assert routes.agent is not None
        assert routes.agent.kind is ApiBackend.BEDROCK
        assert routes.judge is not None

    def test_a_route_error_names_the_variable_not_its_value(self, tmp_path: Path) -> None:
        settings = Settings(
            api_backend=ApiBackend.BEDROCK,
            aws_bearer_token_bedrock="SENTINEL-BEDROCK-TOKEN",  # noqa: S106 — the point of the test
        )
        result = _compile([self._judging_task(tmp_path)], settings=settings)
        assert isinstance(result, PlanErrors)
        assert "AWS_REGION" in result.errors[0].message
        assert "SENTINEL-BEDROCK-TOKEN" not in result.errors[0].message


class TestTheDerivedFactsAreSharedAcrossReplicates:
    """Routes, plugin digests and the template digest are one per task x variant, not per replicate."""

    def test_the_expensive_derivations_run_once_per_task_and_variant(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = 0
        original = checks_module.route_for_task

        def counting(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(checks_module, "route_for_task", counting)
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"})
        result = _plan(_compile([task], options=PlanOptions(repeats=5)))
        assert len(result.tasks) == 5
        assert calls == 1

    def test_every_replicate_shares_one_set_of_digests(self, tmp_path: Path) -> None:
        """Two replicates recording different digests would mean two offers for one resolution."""
        root = plugin_root(tmp_path, "alpha", "beta")
        task = write_task_yaml(
            tmp_path, "t", agent={"type": "claude-code", "plugins": [{"type": "local", "path": str(root)}]}
        )
        result = _plan(_compile([task], options=PlanOptions(repeats=3)))
        staged = [t.staged_plugins for t in result.tasks]
        assert len(staged) == 3
        assert all(s == staged[0] for s in staged)


class TestTheOneOverlay:
    """Experiment defaults and variants set one field set."""

    def test_a_defaults_prompt_plans_a_task_without_one(self, tmp_path: Path) -> None:
        experiment = ExperimentDefinition(
            experiment_id="exp",
            defaults=ExperimentDefaults(initial_prompt="from the defaults"),
            variants=[ExperimentVariant(variant_id="v")],
        )
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"}, initial_prompt=None)
        (entry,) = _plan(_compile([task], experiment=experiment)).tasks
        assert entry.task.initial_prompt == "from the defaults"
        assert entry.lineage["initial_prompt"].source == "experiment-defaults"

    def test_the_default_experiment_prompt_fills_a_task_when_it_is_the_experiment(self, tmp_path: Path) -> None:
        default = default_experiment()
        assert default.defaults is not None
        default = default.model_copy(
            update={"defaults": default.defaults.model_copy(update={"initial_prompt": "from default.yaml"})}
        )
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"}, initial_prompt=None)
        result = compile_plan(
            [task],
            experiment=default,
            default_experiment=default,
            options=PlanOptions(),
            settings=_SETTINGS,
            run_id="run-1",
            created_at=_CREATED_AT,
        )
        (entry,) = _plan(result).tasks
        assert entry.task.initial_prompt == "from default.yaml"
        assert entry.lineage["initial_prompt"].source == "experiment-defaults"

    def test_a_defaults_prompt_skips_a_none_agent_task(self, tmp_path: Path) -> None:
        """A ``type: none`` task needs no prompt, so the fallback leaves it without one."""
        experiment = ExperimentDefinition(
            experiment_id="exp",
            defaults=ExperimentDefaults(initial_prompt="from the defaults"),
            variants=[ExperimentVariant(variant_id="v")],
        )
        task = write_task_yaml(tmp_path, "t", agent={"type": "none"}, initial_prompt=None)
        (entry,) = _plan(_compile([task], experiment=experiment)).tasks
        assert entry.task.initial_prompt is None
        assert "initial_prompt" not in entry.lineage

    def test_a_defaults_prompt_leaves_a_simulated_task_to_its_simulator(self, tmp_path: Path) -> None:
        experiment = ExperimentDefinition(
            experiment_id="exp",
            defaults=ExperimentDefaults(initial_prompt="from the defaults"),
            variants=[ExperimentVariant(variant_id="v")],
        )
        task = write_task_yaml(
            tmp_path,
            "t",
            agent={"type": "claude-code"},
            initial_prompt=None,
            simulation={"enabled": True, "persona": "u", "goal": "g"},
        )
        (entry,) = _plan(_compile([task], experiment=experiment)).tasks
        assert entry.task.initial_prompt is None

    def test_the_cli_driver_beats_a_variant_sandbox_driver(self, tmp_path: Path) -> None:
        experiment = ExperimentDefinition(
            experiment_id="exp",
            variants=[ExperimentVariant.model_validate({"variant_id": "v", "sandbox": {"driver": "docker"}})],
        )
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"})
        (entry,) = _plan(
            _compile([task], experiment=experiment, options=PlanOptions(overrides={"sandbox.driver": "tempdir"}))
        ).tasks
        assert entry.driver == "tempdir"
        assert entry.lineage["sandbox.driver"].source == "cli"

    def test_a_variant_docker_image_on_a_tempdir_task_plans_tempdir(self, tmp_path: Path) -> None:
        experiment = ExperimentDefinition(
            experiment_id="exp",
            variants=[ExperimentVariant.model_validate({"variant_id": "v", "sandbox": {"docker": {"image": "i:1"}}})],
        )
        task = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"})
        result = _plan(_compile([task], experiment=experiment))
        (entry,) = result.tasks
        assert (entry.driver, entry.task.sandbox.docker.image) == ("tempdir", "i:1")
        assert entry.image is None

    def test_a_defaults_prompt_is_not_row_substituted(self, tmp_path: Path) -> None:
        """Rows substitute before the layers, so a defaulted prompt keeps ``${row.x}`` as written."""
        experiment = ExperimentDefinition(
            experiment_id="exp",
            defaults=ExperimentDefaults(initial_prompt="Answer ${row.q}"),
            variants=[ExperimentVariant(variant_id="v")],
        )
        task = write_task_yaml(
            tmp_path,
            "t",
            agent={"type": "claude-code"},
            initial_prompt=None,
            dataset={"rows": [{"id": "a", "q": "alpha"}]},
        )
        (entry,) = _plan(_compile([task], experiment=experiment)).tasks
        assert entry.task.initial_prompt == "Answer ${row.q}"


class TestTheBudgetOnAGatewayRoute:
    """A gateway run ignores the harness's own cost, so an unpriced ``max_usd`` is refused at plan."""

    _GATEWAY: ClassVar[Settings] = Settings(
        api_backend=ApiBackend.LITELLM,
        litellm_base_url="http://gateway:4000",
        litellm_auth_token="gateway-token",  # noqa: S106 — a fake
        litellm_model="gw/m",
    )

    def _task(self, tmp_path: Path, model: str | None) -> Path:
        agent = {"type": "claude-code"} | ({"model": model} if model else {})
        return write_task_yaml(tmp_path, "t", agent=agent, run_limits={"max_usd": 1})

    @pytest.mark.parametrize("model", [None, "nope/nope"])
    def test_an_unpriced_model_is_refused(self, tmp_path: Path, model: str | None) -> None:
        result = _compile([self._task(tmp_path, model)], settings=self._GATEWAY)
        assert isinstance(result, PlanErrors)
        assert [(e.error, e.path) for e in result.errors] == [("HarnessContractError", "run_limits.max_usd")]
        assert "LiteLLM gateway route" in result.errors[0].message

    def test_a_priced_model_is_accepted(self, tmp_path: Path) -> None:
        _plan(_compile([self._task(tmp_path, "claude-haiku-4-5-20251001")], settings=self._GATEWAY))

    def test_a_priced_gateway_model_needs_no_agent_model(self, tmp_path: Path) -> None:
        gateway = self._GATEWAY.model_copy(update={"litellm_model": "claude-haiku-4-5-20251001"})
        _plan(_compile([self._task(tmp_path, None)], settings=gateway))

    def test_a_kind_that_reads_no_route_is_judged_off_the_gateway(self, tmp_path: Path) -> None:
        codex = write_task_yaml(tmp_path, "t", agent={"type": "codex"}, run_limits={"max_usd": 1})
        result = _compile([codex], settings=self._GATEWAY)
        assert isinstance(result, PlanErrors)
        (error,) = result.errors
        assert "does not report its own cost" in error.message
        assert "LiteLLM gateway route" not in error.message
        priced = write_task_yaml(
            tmp_path, "t", agent={"type": "codex", "model": "gpt-5-codex"}, run_limits={"max_usd": 1}
        )
        _plan(_compile([priced], settings=self._GATEWAY))

    def test_a_contract_refusal_does_not_hide_the_gateway_budget(self, tmp_path: Path) -> None:
        agent = {"type": "claude-code", "disallowed_tools": ["LS"]}
        task = write_task_yaml(tmp_path, "t", agent=agent, run_limits={"max_usd": 1})
        result = _compile([task], options=PlanOptions(strict=True), settings=self._GATEWAY)
        assert isinstance(result, PlanErrors)
        assert [e.path for e in result.errors] == ["agent.disallowed_tools", "run_limits.max_usd"]
        assert "LiteLLM gateway route" in result.errors[1].message

    def test_the_same_task_off_the_gateway_needs_no_rate(self, tmp_path: Path) -> None:
        _plan(_compile([self._task(tmp_path, None)]))

    def test_a_harness_that_reads_no_route_gets_no_agent_route(self, tmp_path: Path) -> None:
        """Codex never reads ``LaunchSpec.route``, so the gateway reaches only Claude Code's calls."""
        codex = write_task_yaml(tmp_path, "codex", agent={"type": "codex"})
        claude = write_task_yaml(tmp_path, "claude", agent={"type": "claude-code"})
        plan = _plan(_compile([codex, claude], settings=self._GATEWAY))
        routes = {entry.task.task_id: entry.routes for entry in plan.tasks}
        assert routes["codex"].agent is None
        assert isinstance(routes["claude"].agent, LiteLLMRoute)


class TestTheBudgetReadsTheLaunchModel:
    """``max_usd`` is priced with the model the launch pins, after the routes, beside the contract check."""

    def test_the_kinds_own_settings_reach_the_budget(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "codex"}, run_limits={"max_usd": 1})
        result = compile_plan(
            [task],
            experiment=ExperimentDefinition(experiment_id="exp", variants=[ExperimentVariant(variant_id="v")]),
            default_experiment=default_experiment(),
            options=PlanOptions(),
            settings=_SETTINGS,
            run_id="run-1",
            created_at=_CREATED_AT,
            harness_settings={**KEYED_HARNESS_SETTINGS, "codex": CodexSettings(codex_model="gpt-5-codex")},
        )
        _plan(result)

    def test_a_contract_refusal_and_a_budget_refusal_are_both_listed(self, tmp_path: Path) -> None:
        agent = {"type": "codex", "permission_mode": "acceptEdits"}
        task = write_task_yaml(tmp_path, "t", agent=agent, run_limits={"max_usd": 1})
        result = _compile([task], options=PlanOptions(strict=True))
        assert isinstance(result, PlanErrors)
        assert [e.path for e in result.errors] == ["agent.permission_mode", "run_limits.max_usd"]


class TestTheEffectiveModel:
    """`plan` stores the model the launch pins (ADR 0003#harness-names-effective-model); execute reads it."""

    def test_the_plan_stores_what_the_harness_pins_for_the_resolved_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from coder_eval.harness.registry import registry

        calls: list[tuple[object, object, object]] = []

        def pinned(cls: type[Harness], config: object, route: object, harness_settings: object) -> str:
            calls.append((config, route, harness_settings))
            return "pinned-model"

        monkeypatch.setattr(registry()["claude-code"], "effective_model", classmethod(pinned))
        task = write_task_yaml(tmp_path, "t", agent=_CLAUDE)
        entries = _plan(_compile([task], options=PlanOptions(repeats=2))).tasks
        assert [entry.effective_model for entry in entries] == ["pinned-model", "pinned-model"]
        assert calls == [(entries[0].task.agent, entries[0].routes.agent, None)]

    @staticmethod
    def _codex_plan(task: Path, codex_model: str) -> Plan:
        return _plan(
            compile_plan(
                [task],
                experiment=ExperimentDefinition(experiment_id="exp", variants=[ExperimentVariant(variant_id="v")]),
                default_experiment=default_experiment(),
                options=PlanOptions(),
                settings=_SETTINGS,
                run_id="run-1",
                created_at=_CREATED_AT,
                harness_settings={**KEYED_HARNESS_SETTINGS, "codex": CodexSettings(codex_model=codex_model)},
            )
        )

    def test_the_kinds_own_settings_reach_the_stored_model(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "codex"})
        (entry,) = self._codex_plan(task, "gpt-5-codex").tasks
        assert entry.effective_model == "gpt-5-codex"

    def test_another_launch_model_changes_the_plan_digest(self, tmp_path: Path) -> None:
        task = write_task_yaml(tmp_path, "t", agent={"type": "codex"})
        first, again, other = (self._codex_plan(task, model) for model in ("gpt-a", "gpt-a", "gpt-b"))
        assert plan_digest(first) == plan_digest(again)
        assert plan_digest(first) != plan_digest(other)
        assert plan_differences(first, other) == ["tasks[0].effective_model"]

    def test_a_refused_entry_stores_no_model(self, tmp_path: Path) -> None:
        good = write_task_yaml(tmp_path, "good", agent={**_CLAUDE, "model": "claude-haiku-5-5"})
        bad = write_task_yaml(tmp_path, "bad", agent=_CLAUDE, agnet={})
        plan = _plan(_compile([good, bad], options=_RECORD))
        assert [(entry.task is None, entry.effective_model) for entry in plan.tasks] == [
            (False, "claude-haiku-5-5"),
            (True, None),
        ]


def test_only_the_plan_computes_the_effective_model_for_a_run() -> None:
    """A run-time layer that calls `Harness.effective_model` again can disagree with the plan it runs."""
    run_time = ("kernel", "env", "harness", "pipeline", "reports", "cli")
    package = REPO / "src" / "coder_eval"
    calls = [
        f"{path.relative_to(package)}:{number}"
        for layer in run_time
        for path in sorted((package / layer).rglob("*.py"))
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if re.search(r"(?<!def )\beffective_model\(", line)
    ]
    assert calls == []
