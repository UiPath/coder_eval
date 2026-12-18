"""Dataset fan-out: rows, sampling, substitution, and the ids the run directory will carry."""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

import pytest
import yaml

from coder_eval.resolve.contract import TaskResolutionError
from coder_eval.resolve.dataset import _SMOKE_SAMPLE_SEED, derived_sample_seed, expand_dataset
from coder_eval.resolve.load import load_task
from coder_eval.schema.inputs.task import TaskDefinition
from tests.corpus import own_task_files
from tests.unit.resolve.conftest import base_task_dict
from tests.unit.resolve.conftest import make_task_with_dataset as _make_task_with_dataset


class TestExpandDatasetNoDataset:
    def test_passthrough_when_no_dataset(self, tmp_path: Path) -> None:
        task = TaskDefinition(**base_task_dict())
        expanded = expand_dataset(task, tmp_path)
        assert len(expanded) == 1
        assert expanded[0] is task


class TestExpandDatasetInline:
    def test_expands_rows_with_substitution(self, tmp_path: Path) -> None:
        task = _make_task_with_dataset(
            rows=[
                {"id": "r1", "prompt": "hello", "expected": "foo"},
                {"id": "r2", "prompt": "world", "expected": "bar"},
            ]
        )
        expanded = expand_dataset(task, tmp_path)
        assert [t.task_id for t in expanded] == ["suite/r1", "suite/r2"]
        assert expanded[0].initial_prompt == "Prompt: hello"
        assert expanded[1].initial_prompt == "Prompt: world"
        c0 = expanded[0].success_criteria[0]
        c1 = expanded[1].success_criteria[0]
        assert c0.type == "file_contains"
        assert c0.includes == ["foo"]  # type: ignore[attr-defined]
        assert c0.description == "Output matches foo"
        assert c1.includes == ["bar"]  # type: ignore[attr-defined]

    def test_each_scripted_turn_is_substituted_per_row(self, tmp_path: Path) -> None:
        data = base_task_dict()
        del data["initial_prompt"]
        data["simulation"] = {"enabled": True, "turns": ["Hi, I am ${row.prompt}.", "Say ${row.expected}."]}
        data["dataset"] = {
            "rows": [{"id": "r1", "prompt": "Ann", "expected": "foo"}, {"id": "r2", "prompt": "Bo", "expected": "bar"}]
        }
        expanded = expand_dataset(TaskDefinition(**data), tmp_path)
        assert [t.simulation.turns for t in expanded if t.simulation is not None] == [
            ["Hi, I am Ann.", "Say foo."],
            ["Hi, I am Bo.", "Say bar."],
        ]

    def test_a_dict_value_in_a_turn_names_the_row(self, tmp_path: Path) -> None:
        data = base_task_dict()
        del data["initial_prompt"]
        data["simulation"] = {"enabled": True, "turns": ["${row.prompt}"]}
        data["dataset"] = {"rows": [{"id": "r1", "prompt": {"nested": "dict"}, "expected": "e"}]}
        with pytest.raises(TaskResolutionError, match=r"^Dataset row 0 \(id 'r1'\).*must be a scalar"):
            expand_dataset(TaskDefinition(**data), tmp_path)

    def test_a_read_only_run_command_stays_read_only_on_every_row(self, tmp_path: Path) -> None:
        data = base_task_dict()
        data["success_criteria"] = [
            {"type": "run_command", "command": "grep -q ${row.expected} out.txt", "read_only": True, "description": "d"}
        ]
        data["dataset"] = {
            "rows": [{"id": "r1", "prompt": "a", "expected": "x"}, {"id": "r2", "prompt": "b", "expected": "y"}]
        }
        expanded = expand_dataset(TaskDefinition(**data), tmp_path)
        assert [t.success_criteria[0].model_dump(include={"command", "read_only"}) for t in expanded] == [
            {"command": "grep -q x out.txt", "read_only": True},
            {"command": "grep -q y out.txt", "read_only": True},
        ]

    def test_a_null_row_value_in_a_file_check_include_is_refused_naming_the_row(self, tmp_path: Path) -> None:
        """A ``null`` fills as ``""``, which every file contains."""
        data = base_task_dict()
        data["success_criteria"] = [
            {"type": "file_check", "path": "out.txt", "includes": ["${row.expected}"], "description": "d"}
        ]
        data["dataset"] = {
            "rows": [{"id": "r1", "prompt": "a", "expected": "x"}, {"id": "r2", "prompt": "b", "expected": None}]
        }
        with pytest.raises(
            TaskResolutionError, match=r"^Dataset row 1 \(id 'r2'\).*file_check\.includes holds an empty string"
        ):
            expand_dataset(TaskDefinition(**data), tmp_path)

    def test_dataset_cleared_on_expanded(self, tmp_path: Path) -> None:
        task = _make_task_with_dataset(rows=[{"id": "r1", "prompt": "x", "expected": "y"}])
        expanded = expand_dataset(task, tmp_path)
        assert expanded[0].dataset is None

    def test_suite_id_and_row_id_populated(self, tmp_path: Path) -> None:
        task = _make_task_with_dataset(
            rows=[
                {"id": "r1", "prompt": "p1", "expected": "e1"},
                {"id": "r2", "prompt": "p2", "expected": "e2"},
            ]
        )
        expanded = expand_dataset(task, tmp_path)
        assert all(t.suite_id == "suite" for t in expanded)
        assert [t.row_id for t in expanded] == ["r1", "r2"]

    def test_a_row_id_with_a_trailing_newline_is_refused(self, tmp_path: Path) -> None:
        task = _make_task_with_dataset(rows=[{"id": "r1\n", "prompt": "p1", "expected": "e1"}])
        with pytest.raises(ValueError, match="must match"):
            expand_dataset(task, tmp_path)

    def test_non_dataset_task_has_no_suite_tags(self, tmp_path: Path) -> None:
        task = TaskDefinition(**base_task_dict())
        expanded = expand_dataset(task, tmp_path)
        assert len(expanded) == 1
        assert expanded[0].suite_id is None
        assert expanded[0].row_id is None

    def test_custom_id_field(self, tmp_path: Path) -> None:
        data = base_task_dict()
        data["dataset"] = {
            "id_field": "row_id",
            "rows": [
                {"row_id": "alpha", "prompt": "p1", "expected": "e1"},
                {"row_id": "beta", "prompt": "p2", "expected": "e2"},
            ],
        }
        task = TaskDefinition(**data)
        expanded = expand_dataset(task, tmp_path)
        assert [t.task_id for t in expanded] == ["suite/alpha", "suite/beta"]

    def test_max_rows_random_caps_expansion(self, tmp_path: Path) -> None:
        rows = [{"id": f"r{i}", "prompt": "x", "expected": "y"} for i in range(5)]
        expanded = expand_dataset(_make_task_with_dataset(rows=rows), tmp_path, max_rows=2)
        ids = [t.row_id for t in expanded]
        assert len(ids) == 2
        assert set(ids) <= {f"r{i}" for i in range(5)}
        again = [t.row_id for t in expand_dataset(_make_task_with_dataset(rows=rows), tmp_path, max_rows=2)]
        assert ids == again

    def test_max_rows_is_unbiased_across_paths(self, tmp_path: Path) -> None:
        front = [{"id": f"a{i}", "prompt": "x", "expected": "y"} for i in range(20)]
        back = [{"id": f"z{i}", "prompt": "x", "expected": "y"} for i in range(20)]
        expanded = expand_dataset(_make_task_with_dataset(rows=front + back), tmp_path, max_rows=10)
        assert any((t.row_id or "").startswith("z") for t in expanded)

    def test_max_rows_at_or_above_size_runs_full(self, tmp_path: Path) -> None:
        rows = [{"id": f"r{i}", "prompt": "x", "expected": "y"} for i in range(3)]
        assert len(expand_dataset(_make_task_with_dataset(rows=rows), tmp_path, max_rows=3)) == 3
        assert len(expand_dataset(_make_task_with_dataset(rows=rows), tmp_path, max_rows=99)) == 3

    def test_no_cap_runs_full_dataset(self, tmp_path: Path) -> None:
        task = _make_task_with_dataset(rows=[{"id": f"r{i}", "prompt": "x", "expected": "y"} for i in range(4)])
        expanded = expand_dataset(task, tmp_path)
        assert len(expanded) == 4


class TestExpandDatasetStratifiedSample:
    """``sample_per_stratum``: a random N-per-stratum draw, the activation-suite mode."""

    @staticmethod
    def _stratified_rows() -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        rows += [{"id": f"a-{i}", "prompt": "p", "expected": "e", "expected_skill": "skill-a"} for i in range(8)]
        rows += [{"id": f"b-{i}", "prompt": "p", "expected": "e", "expected_skill": "skill-b"} for i in range(5)]
        rows += [{"id": f"c-{i}", "prompt": "p", "expected": "e", "expected_skill": "skill-c"} for i in range(2)]
        rows += [{"id": f"n-{i}", "prompt": "p", "expected": "e", "expected_skill": ""} for i in range(6)]
        return rows

    @staticmethod
    def _counts_by_stratum(expanded: list[TaskDefinition]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for t in expanded:
            assert t.row_id is not None
            counts[t.row_id.split("-")[0]] = counts.get(t.row_id.split("-")[0], 0) + 1
        return counts

    def test_caps_each_stratum_and_takes_small_whole(self, tmp_path: Path) -> None:
        task = _make_task_with_dataset(rows=self._stratified_rows(), sample_per_stratum=3, sample_seed=42)
        expanded = expand_dataset(task, tmp_path)
        assert self._counts_by_stratum(expanded) == {"a": 3, "b": 3, "c": 2, "n": 3}
        assert len(expanded) == 11

    def test_deterministic_under_seed(self, tmp_path: Path) -> None:
        rows = self._stratified_rows()
        ids1 = [
            t.row_id
            for t in expand_dataset(_make_task_with_dataset(rows=rows, sample_per_stratum=3, sample_seed=7), tmp_path)
        ]
        ids2 = [
            t.row_id
            for t in expand_dataset(_make_task_with_dataset(rows=rows, sample_per_stratum=3, sample_seed=7), tmp_path)
        ]
        assert ids1 == ids2

    def test_different_seeds_draw_differently(self, tmp_path: Path) -> None:
        rows = self._stratified_rows()
        ids_a = {
            t.row_id
            for t in expand_dataset(_make_task_with_dataset(rows=rows, sample_per_stratum=3, sample_seed=1), tmp_path)
        }
        ids_b = {
            t.row_id
            for t in expand_dataset(_make_task_with_dataset(rows=rows, sample_per_stratum=3, sample_seed=2), tmp_path)
        }
        assert ids_a != ids_b

    def test_unseeded_redraws_each_run(self, tmp_path: Path) -> None:
        rows = self._stratified_rows()
        draws = {
            frozenset(
                t.row_id for t in expand_dataset(_make_task_with_dataset(rows=rows, sample_per_stratum=3), tmp_path)
            )
            for _ in range(6)
        }
        assert len(draws) > 1

    def test_seeded_is_reproducible(self, tmp_path: Path) -> None:
        rows = self._stratified_rows()
        first = {
            t.row_id
            for t in expand_dataset(_make_task_with_dataset(rows=rows, sample_per_stratum=3, sample_seed=99), tmp_path)
        }
        second = {
            t.row_id
            for t in expand_dataset(_make_task_with_dataset(rows=rows, sample_per_stratum=3, sample_seed=99), tmp_path)
        }
        assert first == second

    def test_custom_stratify_field(self, tmp_path: Path) -> None:
        rows = [{"id": f"r{i}", "prompt": "p", "expected": "e", "bucket": "x" if i % 2 else "y"} for i in range(10)]
        task = _make_task_with_dataset(rows=rows, sample_per_stratum=2, stratify_field="bucket", sample_seed=0)
        expanded = expand_dataset(task, tmp_path)
        assert len(expanded) == 4

    def test_cli_max_rows_overrides_stratified(self, tmp_path: Path) -> None:
        task = _make_task_with_dataset(rows=self._stratified_rows(), sample_per_stratum=3, sample_seed=42)
        expanded = expand_dataset(task, tmp_path, max_rows=4)
        assert len(expanded) == 4

    def test_arg_applies_when_yaml_absent(self, tmp_path: Path) -> None:
        task = _make_task_with_dataset(rows=self._stratified_rows())
        assert task.dataset is not None
        assert task.dataset.sample_per_stratum is None
        expanded = expand_dataset(task, tmp_path, sample_per_stratum=3)
        assert self._counts_by_stratum(expanded) == {"a": 3, "b": 3, "c": 2, "n": 3}

    def test_arg_overrides_yaml_value(self, tmp_path: Path) -> None:
        task = _make_task_with_dataset(rows=self._stratified_rows(), sample_per_stratum=2)
        expanded = expand_dataset(task, tmp_path, sample_per_stratum=4)
        assert self._counts_by_stratum(expanded) == {"a": 4, "b": 4, "c": 2, "n": 4}

    def test_max_rows_overrides_arg(self, tmp_path: Path) -> None:
        task = _make_task_with_dataset(rows=self._stratified_rows())
        expanded = expand_dataset(task, tmp_path, max_rows=4, sample_per_stratum=3)
        assert len(expanded) == 4

    def test_cli_arg_is_nondeterministic_by_default(self, tmp_path: Path) -> None:
        rows = self._stratified_rows()
        task = _make_task_with_dataset(rows=rows)
        assert task.dataset is not None
        assert task.dataset.sample_seed is None
        draws = {frozenset(t.row_id for t in expand_dataset(task, tmp_path, sample_per_stratum=3)) for _ in range(6)}
        assert len(draws) > 1

    def test_dataset_seed_wins_over_cli_arg(self, tmp_path: Path) -> None:
        rows = self._stratified_rows()
        yaml_only = _make_task_with_dataset(rows=rows, sample_per_stratum=3, sample_seed=99)
        with_flag = _make_task_with_dataset(rows=rows, sample_seed=99)
        ids_yaml = [t.row_id for t in expand_dataset(yaml_only, tmp_path)]
        ids_flag = [t.row_id for t in expand_dataset(with_flag, tmp_path, sample_per_stratum=3)]
        assert ids_flag == ids_yaml


class TestTheRunIdSeedsAnUnseededDraw:
    """With no ``sample_seed``, the run id and the task id seed the stratified draw."""

    @staticmethod
    def _ids(task: TaskDefinition, tmp_path: Path, **kwargs: Any) -> list[str | None]:
        return [t.row_id for t in expand_dataset(task, tmp_path, **kwargs)]

    @staticmethod
    def _unseeded() -> TaskDefinition:
        return _make_task_with_dataset(rows=TestExpandDatasetStratifiedSample._stratified_rows(), sample_per_stratum=1)

    def test_the_seed_is_a_function_of_the_run_and_the_task(self) -> None:
        assert derived_sample_seed("r1", "t") == derived_sample_seed("r1", "t")
        assert derived_sample_seed("r1", "t") != derived_sample_seed("r2", "t")
        assert derived_sample_seed("r1", "t") != derived_sample_seed("r1", "u")

    def test_a_non_ascii_id_is_hashed(self) -> None:
        assert derived_sample_seed("run-é", "tâche") == derived_sample_seed("run-é", "tâche")
        assert derived_sample_seed("run-é", "t") != derived_sample_seed("run-e", "t")

    def test_one_run_id_draws_the_same_rows_twice(self, tmp_path: Path) -> None:
        task = self._unseeded()
        assert self._ids(task, tmp_path, run_id="r1") == self._ids(task, tmp_path, run_id="r1")

    def test_other_run_ids_draw_other_rows(self, tmp_path: Path) -> None:
        task = self._unseeded()
        draws = {tuple(self._ids(task, tmp_path, run_id=f"r{i}")) for i in range(1, 21)}
        assert len(draws) >= 2

    def test_the_cli_count_is_seeded_by_the_run_id_too(self, tmp_path: Path) -> None:
        task = _make_task_with_dataset(rows=TestExpandDatasetStratifiedSample._stratified_rows())
        first = self._ids(task, tmp_path, sample_per_stratum=1, run_id="r1")
        assert first == self._ids(task, tmp_path, sample_per_stratum=1, run_id="r1")

    @pytest.mark.parametrize("seed", [0, 7])
    def test_a_set_seed_ignores_the_run_id(self, tmp_path: Path, seed: int) -> None:
        task = _make_task_with_dataset(
            rows=TestExpandDatasetStratifiedSample._stratified_rows(), sample_per_stratum=1, sample_seed=seed
        )
        unrun = self._ids(task, tmp_path)
        assert {tuple(self._ids(task, tmp_path, run_id=f"r{i}")) for i in range(1, 21)} == {tuple(unrun)}

    def test_the_smoke_sample_ignores_the_run_id(self, tmp_path: Path) -> None:
        task = self._unseeded()
        assert self._ids(task, tmp_path, max_rows=4, run_id="r1") == self._ids(task, tmp_path, max_rows=4, run_id="r2")


class TestExpandDatasetJsonl:
    def test_loads_jsonl(self, tmp_path: Path) -> None:
        ds_path = tmp_path / "rows.jsonl"
        ds_path.write_text(
            "\n".join(
                [
                    json.dumps({"id": "j1", "prompt": "jp1", "expected": "je1"}),
                    json.dumps({"id": "j2", "prompt": "jp2", "expected": "je2"}),
                    "",
                ]
            ),
            encoding="utf-8",
        )
        task = _make_task_with_dataset(paths=["rows.jsonl"])
        expanded = expand_dataset(task, tmp_path)
        assert [t.task_id for t in expanded] == ["suite/j1", "suite/j2"]
        assert expanded[0].initial_prompt == "Prompt: jp1"

    def test_missing_file(self, tmp_path: Path) -> None:
        task = _make_task_with_dataset(paths=["does_not_exist.jsonl"])
        with pytest.raises(FileNotFoundError):
            expand_dataset(task, tmp_path)

    def test_relative_subdir_path(self, tmp_path: Path) -> None:
        (tmp_path / "datasets").mkdir()
        (tmp_path / "datasets" / "rows.jsonl").write_text(
            json.dumps({"id": "s1", "prompt": "sp", "expected": "se"}) + "\n", encoding="utf-8"
        )
        task = _make_task_with_dataset(paths=["datasets/rows.jsonl"])
        assert [t.task_id for t in expand_dataset(task, tmp_path)] == ["suite/s1"]

    def test_relative_parent_path(self, tmp_path: Path) -> None:
        (tmp_path / "datasets").mkdir()
        (tmp_path / "tasks").mkdir()
        (tmp_path / "datasets" / "rows.jsonl").write_text(
            json.dumps({"id": "p1", "prompt": "pp", "expected": "pe"}) + "\n", encoding="utf-8"
        )
        task = _make_task_with_dataset(paths=["../datasets/rows.jsonl"])
        assert [t.task_id for t in expand_dataset(task, tmp_path / "tasks")] == ["suite/p1"]

    def test_absolute_path(self, tmp_path: Path) -> None:
        ds_path = tmp_path / "abs.jsonl"
        ds_path.write_text(json.dumps({"id": "a1", "prompt": "ap", "expected": "ae"}) + "\n", encoding="utf-8")
        task = _make_task_with_dataset(paths=[str(ds_path)])
        other_dir = tmp_path / "other"
        other_dir.mkdir()
        assert [t.task_id for t in expand_dataset(task, other_dir)] == ["suite/a1"]

    def test_malformed_jsonl_line(self, tmp_path: Path) -> None:
        (tmp_path / "rows.jsonl").write_text(
            '{"id": "ok", "prompt": "p", "expected": "e"}\n{not json}\n', encoding="utf-8"
        )
        task = _make_task_with_dataset(paths=["rows.jsonl"])
        with pytest.raises(ValueError, match="invalid JSON on line 2"):
            expand_dataset(task, tmp_path)

    def test_non_object_row(self, tmp_path: Path) -> None:
        (tmp_path / "rows.jsonl").write_text('["not", "an", "object"]\n', encoding="utf-8")
        task = _make_task_with_dataset(paths=["rows.jsonl"])
        with pytest.raises(ValueError, match="not a JSON object"):
            expand_dataset(task, tmp_path)


class TestExpandDatasetValidation:
    def test_missing_id_field(self, tmp_path: Path) -> None:
        task = _make_task_with_dataset(rows=[{"prompt": "x", "expected": "y"}])
        with pytest.raises(ValueError, match="missing id_field 'id'"):
            expand_dataset(task, tmp_path)

    def test_duplicate_row_ids(self, tmp_path: Path) -> None:
        task = _make_task_with_dataset(
            rows=[
                {"id": "same", "prompt": "p1", "expected": "e1"},
                {"id": "same", "prompt": "p2", "expected": "e2"},
            ]
        )
        with pytest.raises(ValueError, match="Duplicate dataset row id"):
            expand_dataset(task, tmp_path)

    def test_empty_dataset(self, tmp_path: Path) -> None:
        (tmp_path / "rows.jsonl").write_text("", encoding="utf-8")
        task = _make_task_with_dataset(paths=["rows.jsonl"])
        with pytest.raises(ValueError, match="empty"):
            expand_dataset(task, tmp_path)

    def test_unsafe_row_id_slash(self, tmp_path: Path) -> None:
        task = _make_task_with_dataset(rows=[{"id": "bad/id", "prompt": "p", "expected": "e"}])
        with pytest.raises(ValueError, match="must match"):
            expand_dataset(task, tmp_path)

    def test_unsafe_row_id_space(self, tmp_path: Path) -> None:
        task = _make_task_with_dataset(rows=[{"id": "bad id", "prompt": "p", "expected": "e"}])
        with pytest.raises(ValueError, match="must match"):
            expand_dataset(task, tmp_path)

    def test_unsafe_row_id_empty(self, tmp_path: Path) -> None:
        task = _make_task_with_dataset(rows=[{"id": "", "prompt": "p", "expected": "e"}])
        with pytest.raises(ValueError, match="must match"):
            expand_dataset(task, tmp_path)

    def test_the_duplicate_check_is_per_dataset(self, tmp_path: Path) -> None:
        """``seen_ids`` is local to one call, so two tasks may reuse a row id."""
        rows = [{"id": "shared", "prompt": "p", "expected": "e"}]
        first = expand_dataset(_make_task_with_dataset(rows=rows), tmp_path)
        second = expand_dataset(_make_task_with_dataset(rows=rows), tmp_path)
        assert [t.row_id for t in first] == [t.row_id for t in second] == ["shared"]

    def test_a_bad_id_in_an_undrawn_row_is_refused_under_sample(self, tmp_path: Path) -> None:
        rows: list[dict[str, Any]] = [{"id": f"r{i}", "prompt": "p", "expected": "e"} for i in range(4)]
        rows.append({"id": "bad id!", "prompt": "p", "expected": "e"})
        assert random.Random(_SMOKE_SAMPLE_SEED).sample(rows, 1)[0]["id"] != "bad id!"  # noqa: S311 — reproduces the draw
        with pytest.raises(ValueError, match="must match"):
            expand_dataset(_make_task_with_dataset(rows=rows), tmp_path, max_rows=1)

    @pytest.mark.parametrize("seed", range(10))
    def test_a_duplicate_in_an_undrawn_stratum_is_refused(self, tmp_path: Path, seed: int) -> None:
        rows = [
            {"id": "a-0", "prompt": "p", "expected": "e", "expected_skill": "a"},
            {"id": "b-0", "prompt": "p", "expected": "e", "expected_skill": "b"},
            {"id": "b-0", "prompt": "p", "expected": "e", "expected_skill": "b"},
        ]
        task = _make_task_with_dataset(rows=rows, sample_per_stratum=1, sample_seed=seed)
        with pytest.raises(ValueError, match="Duplicate dataset row id"):
            expand_dataset(task, tmp_path)

    def test_a_missing_id_field_in_an_undrawn_row_is_refused(self, tmp_path: Path) -> None:
        rows: list[dict[str, Any]] = [{"id": f"r{i}", "prompt": "p", "expected": "e"} for i in range(4)]
        rows.append({"prompt": "p", "expected": "e"})
        assert "id" in random.Random(_SMOKE_SAMPLE_SEED).sample(rows, 1)[0]  # noqa: S311 — reproduces the draw
        with pytest.raises(ValueError, match=r"Dataset row 4 .* missing id_field 'id'"):
            expand_dataset(_make_task_with_dataset(rows=rows), tmp_path, max_rows=1)

    def test_unknown_row_var_in_prompt(self, tmp_path: Path) -> None:
        data = base_task_dict()
        data["initial_prompt"] = "Prompt: ${row.does_not_exist}"
        data["dataset"] = {"rows": [{"id": "r1", "prompt": "p", "expected": "e"}]}
        task = TaskDefinition(**data)
        with pytest.raises(
            TaskResolutionError, match=r"^Dataset row 0 \(id 'r1'\) for task 'suite': \$\{row\.does_not_exist\}"
        ):
            expand_dataset(task, tmp_path)

    def test_the_same_missing_key_in_several_rows_is_one_refusal_for_the_first(self, tmp_path: Path) -> None:
        data = base_task_dict()
        data["initial_prompt"] = "Prompt: ${row.missing}"
        data["dataset"] = {"rows": [{"id": "r1", "prompt": "p"}, {"id": "r2", "prompt": "q"}]}
        with pytest.raises(TaskResolutionError, match=r"^Dataset row 0 \(id 'r1'\)"):
            expand_dataset(TaskDefinition(**data), tmp_path)

    def test_nested_value_rejected(self, tmp_path: Path) -> None:
        task = _make_task_with_dataset(rows=[{"id": "r1", "prompt": {"nested": "dict"}, "expected": "e"}])
        with pytest.raises(TaskResolutionError, match=r"^Dataset row 0 \(id 'r1'\).*must be a scalar"):
            expand_dataset(task, tmp_path)

    def test_a_refused_drawn_row_is_numbered_by_its_place_in_the_dataset(self, tmp_path: Path) -> None:
        rows: list[dict[str, Any]] = [{"id": f"r{i}", "expected": "e"} for i in range(5)]
        drawn = random.Random(_SMOKE_SAMPLE_SEED).sample(rows, 1)[0]  # noqa: S311 — reproduces the draw
        index = rows.index(drawn)
        assert index > 0
        with pytest.raises(TaskResolutionError, match=rf"^Dataset row {index} \(id 'r{index}'\)"):
            expand_dataset(_make_task_with_dataset(rows=rows), tmp_path, max_rows=1)


class TestExpandDatasetMultiPath:
    def test_concatenates_files_in_order(self, tmp_path: Path) -> None:
        (tmp_path / "pos.jsonl").write_text(
            json.dumps({"id": "p1", "prompt": "pp1", "expected": "ee1", "label": "yes"})
            + "\n"
            + json.dumps({"id": "p2", "prompt": "pp2", "expected": "ee2", "label": "yes"})
            + "\n",
            encoding="utf-8",
        )
        (tmp_path / "neg.jsonl").write_text(
            json.dumps({"id": "n1", "prompt": "nn1", "expected": "ne1", "label": "no"}) + "\n", encoding="utf-8"
        )
        task = _make_task_with_dataset(paths=["pos.jsonl", "neg.jsonl"])
        expanded = expand_dataset(task, tmp_path)
        assert [t.row_id for t in expanded] == ["p1", "p2", "n1"]
        assert all(t.dataset is None for t in expanded)

    def test_missing_file_raises(self, tmp_path: Path) -> None:
        task = _make_task_with_dataset(paths=["missing.jsonl"])
        with pytest.raises(FileNotFoundError):
            expand_dataset(task, tmp_path)


def _dataset_task_files() -> list[Path]:
    """Every corpus task YAML whose authored mapping carries a ``dataset:`` block."""
    found: list[Path] = []
    for path in own_task_files():
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("dataset"):
            found.append(path)
    return found


def _expected_row_count(task_file: Path) -> int:
    """The row count the YAML declares, read by the test rather than by the loader."""
    dataset = yaml.safe_load(task_file.read_text(encoding="utf-8"))["dataset"]
    if dataset.get("rows") is not None:
        return len(dataset["rows"])
    total = 0
    for raw in dataset["paths"]:
        path = Path(raw)
        resolved = path if path.is_absolute() else (task_file.parent / path).resolve()
        total += sum(1 for line in resolved.read_text(encoding="utf-8").splitlines() if line.strip())
    return total


def test_the_corpus_has_dataset_tasks_to_check() -> None:
    """Two dataset tasks in the live corpus."""
    assert len(_dataset_task_files()) == 2


@pytest.mark.parametrize("task_file", _dataset_task_files(), ids=lambda p: p.stem)
def test_every_corpus_dataset_task_fans_out_to_its_row_count(task_file: Path, tmp_path: Path) -> None:
    task = load_task(task_file, environ={"PLUGIN_PATH": str(tmp_path)}).task
    expanded = expand_dataset(task, task_file.parent)
    assert len(expanded) == _expected_row_count(task_file)
    for t in expanded:
        assert t.task_id == f"{t.suite_id}/{t.row_id}"


def test_a_row_that_fills_a_sentinel_label_is_refused_naming_the_row(tmp_path: Path) -> None:
    """The row's label is validated after the fill, like an authored one."""
    data = base_task_dict()
    data["success_criteria"] = [
        {
            "type": "classification_match",
            "path": "label.txt",
            "expected_label": "${row.expected}",
            "allowed_labels": ["positive", "negative"],
            "description": "label",
        }
    ]
    data["dataset"] = {
        "rows": [{"id": "r1", "prompt": "p", "expected": "positive"}, {"id": "r2", "prompt": "p", "expected": "(none)"}]
    }
    with pytest.raises(TaskResolutionError) as refused:
        expand_dataset(TaskDefinition(**data), tmp_path)
    assert "Dataset row 1 (id 'r2')" in str(refused.value)
    assert "'(none)' is a sentinel" in str(refused.value)
    assert "input_value" not in str(refused.value), "the row's values are not echoed back"


def test_a_row_that_fills_a_label_outside_the_allowed_set_is_refused_naming_the_row(tmp_path: Path) -> None:
    """The label is checked against ``allowed_labels`` after the fill: such a row can never pass."""
    data = base_task_dict()
    data["success_criteria"] = [
        {
            "type": "classification_match",
            "path": "label.txt",
            "expected_label": "${row.expected}",
            "allowed_labels": ["positive", "negative"],
            "description": "label",
        }
    ]
    data["dataset"] = {
        "rows": [
            {"id": "r1", "prompt": "p", "expected": "positive"},
            {"id": "r2", "prompt": "p", "expected": "neutral"},
        ]
    }
    with pytest.raises(TaskResolutionError) as refused:
        expand_dataset(TaskDefinition(**data), tmp_path)
    assert "Dataset row 1 (id 'r2')" in str(refused.value)
    assert "expected_label 'neutral' is not in allowed_labels" in str(refused.value)
