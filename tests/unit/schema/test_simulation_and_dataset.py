"""``simulation:`` and ``dataset:``: shape only. The fan-out is `tests/unit/resolve/test_dataset.py`'s, the dialog
`tests/contract/harness/test_dialog_end_to_end.py`'s."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from coder_eval.schema.inputs.dataset import Dataset
from coder_eval.schema.inputs.judge_defaults import DEFAULT_JUDGE_MODEL
from coder_eval.schema.inputs.simulation import (
    _MODEL_USER_FIELDS,
    DEFAULT_DIALOG_TOKEN_BUDGET,
    DEFAULT_SIMULATION_STOP_TOKEN,
    DEFAULT_SIMULATOR_MODEL,
    SimulationConfig,
)
from coder_eval.schema.inputs.task import ResolvedTask
from tests import factories


def simulation(**fields: Any) -> SimulationConfig:
    return SimulationConfig.model_validate({"persona": "a tester", "goal": "ship it", **fields})


def test_the_simulation_defaults() -> None:
    """The defaults: disabled, and coherent as they stand."""
    config = simulation()
    assert config.stop_token == DEFAULT_SIMULATION_STOP_TOKEN
    assert config.model == DEFAULT_SIMULATOR_MODEL
    assert config.enabled is False
    assert config.max_turns == 8
    assert config.max_reply_tokens == 1024
    assert config.n_trials == 1
    assert config.check_criteria == "end_of_dialog"
    # False so the default `check_criteria` pairing is internally consistent.
    assert config.stop_on_criteria_pass is False
    assert config.max_total_tokens == DEFAULT_DIALOG_TOKEN_BUDGET


def test_the_dialog_budget_defaults_to_the_adr_value() -> None:
    assert DEFAULT_DIALOG_TOKEN_BUDGET == 2_000_000
    assert simulation().max_total_tokens == DEFAULT_DIALOG_TOKEN_BUDGET
    assert SimulationConfig.model_fields["max_total_tokens"].default == DEFAULT_DIALOG_TOKEN_BUDGET


def test_null_removes_the_budget() -> None:
    assert simulation(max_total_tokens=None).max_total_tokens is None


@pytest.mark.parametrize("budget", [0, -1])
def test_zero_is_refused(budget: int) -> None:
    with pytest.raises(ValidationError, match="max_total_tokens"):
        simulation(max_total_tokens=budget)


def test_the_stop_token_may_not_be_empty() -> None:
    with pytest.raises(ValidationError):
        simulation(stop_token="")


@pytest.mark.parametrize("max_turns", [0, 501])
def test_max_turns_is_bounded(max_turns: int) -> None:
    with pytest.raises(ValidationError):
        simulation(max_turns=max_turns)


def test_a_dialog_of_500_turns_loads() -> None:
    assert simulation(max_turns=500).turn_limit == 500


def test_a_script_of_500_turns_loads() -> None:
    assert scripted(turns=["go"] * 500).turn_limit == 500


def test_a_script_of_501_turns_is_refused() -> None:
    with pytest.raises(ValidationError, match="turns"):
        scripted(turns=["go"] * 501)


@pytest.mark.parametrize("cap", [0, 16385])
def test_max_reply_tokens_is_bounded(cap: int) -> None:
    with pytest.raises(ValidationError, match=r"max_reply_tokens\n.*(greater|less) than or equal"):
        simulation(max_reply_tokens=cap)


@pytest.mark.parametrize("cap", [1, 16384])
def test_max_reply_tokens_takes_its_bounds(cap: int) -> None:
    assert simulation(max_reply_tokens=cap).max_reply_tokens == cap


def test_max_reply_tokens_steers_only_a_model_user() -> None:
    assert scripted(max_reply_tokens=2048).changed_model_user_fields == ("max_reply_tokens",)


@pytest.mark.parametrize("n_trials", [0, 101])
def test_n_trials_is_bounded(n_trials: int) -> None:
    with pytest.raises(ValidationError):
        simulation(n_trials=n_trials)


def test_the_simulator_model_tracks_the_judge_default() -> None:
    """Both are evaluator-side, so they move together while the subject under test varies."""
    assert DEFAULT_SIMULATOR_MODEL == DEFAULT_JUDGE_MODEL


def test_persona_and_goal_are_required() -> None:
    with pytest.raises(ValidationError):
        SimulationConfig.model_validate({"persona": "a tester"})


def test_an_unknown_simulation_key_is_rejected() -> None:
    with pytest.raises(ValidationError, match="persna"):
        SimulationConfig.model_validate({"persona": "a", "goal": "b", "persna": "c"})


def test_a_simulation_round_trips() -> None:
    config = simulation(max_turns=4, stop_token="<<<DONE>>>")  # noqa: S106 — a sentinel, not a credential
    assert SimulationConfig.model_validate(config.model_dump()) == config


def test_a_dataset_must_name_rows_or_paths() -> None:
    with pytest.raises(ValidationError, match="either 'paths' or 'rows'"):
        Dataset()


def test_inline_rows_are_kept() -> None:
    dataset = Dataset.model_validate({"rows": [{"id": "r1", "x": 1}, {"id": "r2", "x": 2}]})
    assert dataset.rows is not None
    assert len(dataset.rows) == 2


def test_a_jsonl_path_is_not_opened_at_validation() -> None:
    """`resolve` reads the file; the model only records where it is."""
    assert Dataset.model_validate({"paths": ["nowhere/rows.jsonl"]}).paths == ["nowhere/rows.jsonl"]


def test_an_unknown_dataset_key_is_rejected() -> None:
    with pytest.raises(ValidationError, match="rowz"):
        Dataset.model_validate({"rowz": []})


def test_a_dataset_round_trips() -> None:
    dataset = Dataset.model_validate({"rows": [{"id": "r1"}]})
    assert Dataset.model_validate(dataset.model_dump()) == dataset


class TestEveryRejectionBranchOfADatasetOrSimulation:
    """One case per `raise` these validators own, each asserting a distinctive phrase."""

    def test_a_dataset_names_a_source(self) -> None:
        with pytest.raises(ValidationError, match="either 'paths' or 'rows'"):
            Dataset.model_validate({})

    def test_a_dataset_names_only_one_source(self) -> None:
        with pytest.raises(ValidationError, match="only one of 'paths' or 'rows'"):
            Dataset.model_validate({"paths": ["rows.jsonl"], "rows": [{"id": "r1"}]})

    def test_an_empty_paths_list_is_not_a_source(self) -> None:
        with pytest.raises(ValidationError, match="must be a non-empty list"):
            Dataset.model_validate({"paths": []})

    @pytest.mark.parametrize("field", ["persona", "goal"])
    @pytest.mark.parametrize("value", ["", "   "], ids=["empty", "blank"])
    def test_a_blank_persona_or_goal_is_refused(self, field: str, value: str) -> None:
        with pytest.raises(ValidationError, match="must be a non-empty string"):
            simulation(**{field: value})

    def test_stopping_on_a_criteria_pass_needs_criteria_checked_every_turn(self) -> None:
        with pytest.raises(ValidationError, match="requires check_criteria='every_turn' or 'both'"):
            simulation(stop_on_criteria_pass=True, check_criteria="end_of_dialog")

    @pytest.mark.parametrize("when", ["every_turn", "both"])
    def test_either_per_turn_setting_satisfies_it(self, when: str) -> None:
        assert simulation(stop_on_criteria_pass=True, check_criteria=when).check_criteria == when


def scripted(**fields: Any) -> SimulationConfig:
    return SimulationConfig.model_validate({"enabled": True, "turns": ["first", "second", "third"], **fields})


class TestAScriptedUser:
    """``turns`` scripts the user. A model-user field beside it is refused at plan (`test_compile_plan.py`)."""

    def test_turns_alone_are_valid_and_cap_the_dialog(self) -> None:
        config = scripted()
        assert config.scripted is True
        assert config.turn_limit == 3
        assert config.max_turns == SimulationConfig.model_fields["max_turns"].default
        assert (config.persona, config.goal) == (None, None)

    def test_every_field_steers_a_model_user_or_serves_both(self) -> None:
        """A new field that steers a model user and is not in ``_MODEL_USER_FIELDS`` would pass silently on a
        scripted task, so each new field is put in one set or the other here."""
        both = {"enabled", "turns", "max_total_tokens", "n_trials"}
        assert both.isdisjoint(_MODEL_USER_FIELDS)
        assert set(SimulationConfig.model_fields) == both | set(_MODEL_USER_FIELDS)

    def test_a_simulated_user_is_capped_by_max_turns(self) -> None:
        config = simulation(max_turns=5)
        assert config.scripted is False
        assert config.turn_limit == 5

    def test_max_turns_at_its_default_is_accepted(self) -> None:
        assert scripted(max_turns=8).turn_limit == 3

    def test_neither_turns_nor_persona_and_goal_is_refused(self) -> None:
        with pytest.raises(ValidationError, match=r"goal are required unless simulation\.turns is set"):
            SimulationConfig.model_validate({"enabled": True})

    @pytest.mark.parametrize("turn", ["", "   "], ids=["empty", "blank"])
    def test_a_blank_turn_is_refused(self, turn: str) -> None:
        with pytest.raises(ValidationError, match="every turn must be a non-empty string"):
            scripted(turns=["first", turn])

    def test_an_empty_script_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="turns"):
            scripted(turns=[])

    def test_a_disabled_script_is_refused(self) -> None:
        with pytest.raises(ValidationError, match=r"simulation\.turns needs simulation\.enabled: true"):
            scripted(enabled=False)

    def test_a_full_dump_reloads_equal(self) -> None:
        """``plan.json`` holds every field, and a scripted config reloads from it."""
        config = scripted(n_trials=2, max_total_tokens=None)
        assert SimulationConfig.model_validate_json(config.model_dump_json()) == config
        assert SimulationConfig.model_validate(config.model_dump()) == config

    def test_a_dump_whose_model_is_no_longer_the_default_reloads(self) -> None:
        """A stored ``plan.json`` holds the simulator default of its day; a later default must not refuse it."""
        dump = scripted().model_dump() | {"model": "a-retired-default"}
        assert SimulationConfig.model_validate(dump).model == "a-retired-default"
        task = factories.task(initial_prompt=None, simulation=dump).model_dump(mode="json")
        assert ResolvedTask.model_validate_json(json.dumps(task)).simulation == SimulationConfig.model_validate(dump)
