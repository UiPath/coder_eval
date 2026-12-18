"""``ExperimentDefinition``: the variants, the defaults block and what an experiment may set."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from coder_eval.schema.inputs.experiment import (
    ExperimentDefaults,
    ExperimentDefinition,
    ExperimentVariant,
)


def experiment(**fields: Any) -> ExperimentDefinition:
    base: dict[str, Any] = {
        "experiment_id": "e",
        "description": "d",
        "variants": [{"variant_id": "a"}, {"variant_id": "b"}],
    }
    return ExperimentDefinition.model_validate({**base, **fields})


def test_a_minimal_experiment_validates() -> None:
    assert [variant.variant_id for variant in experiment().variants] == ["a", "b"]


def test_an_unknown_top_level_key_is_rejected() -> None:
    with pytest.raises(ValidationError, match="varients"):
        experiment(varients=[])


def test_top_level_defaults_template_sources_and_a_plain_sandbox_are_accepted() -> None:
    defaults = {"template_sources": [{"type": "template_dir", "path": "/t"}], "sandbox": {"driver": "docker"}}
    assert experiment(defaults=defaults).defaults is not None


def test_a_variant_rejects_an_unknown_key() -> None:
    with pytest.raises(ValidationError, match="varient_id"):
        ExperimentVariant.model_validate({"variant_id": "a", "varient_id": "b"})


def test_two_variants_may_not_share_an_id() -> None:
    with pytest.raises(ValidationError):
        experiment(variants=[{"variant_id": "a"}, {"variant_id": "a"}])


def test_a_variant_carries_partial_agent_overrides() -> None:
    variant = ExperimentVariant.model_validate({"variant_id": "a", "agent": {"model": "claude-haiku-4-5-20251001"}})
    assert variant.agent == {"model": "claude-haiku-4-5-20251001"}


def test_a_variant_pins_the_driver_under_sandbox() -> None:
    variant = ExperimentVariant.model_validate({"variant_id": "a", "sandbox": {"driver": "docker"}})
    assert variant.sandbox is not None
    assert variant.sandbox.driver == "docker"


def test_an_unknown_driver_is_rejected() -> None:
    """The driver is a Literal: a bare name here would accept anything."""
    with pytest.raises(ValidationError):
        ExperimentVariant.model_validate({"variant_id": "a", "sandbox": {"driver": "podman"}})


def test_a_variant_refuses_a_top_level_driver_and_names_the_fix() -> None:
    with pytest.raises(ValidationError, match=r"variant\.driver is not a field; set variant\.sandbox\.driver instead"):
        ExperimentVariant.model_validate({"variant_id": "a", "driver": "docker"})


def test_both_layers_declare_one_overlay_field_set() -> None:
    assert set(ExperimentVariant.model_fields) - {"variant_id", "description"} == set(ExperimentDefaults.model_fields)
    assert not {"variant_id", "description"} & set(ExperimentDefaults.model_fields)


@pytest.mark.parametrize(
    ("model", "data", "layer"),
    [
        (ExperimentDefaults, {}, "defaults"),
        (ExperimentVariant, {"variant_id": "a"}, "variant"),
    ],
    ids=["defaults", "variant"],
)
def test_nested_sandbox_template_sources_is_refused_naming_the_layer(
    model: type[ExperimentDefaults | ExperimentVariant], data: dict[str, Any], layer: str
) -> None:
    nested = {"sandbox": {"template_sources": [{"type": "template_dir", "path": "/t"}]}}
    with pytest.raises(
        ValidationError, match=rf"{layer}\.sandbox\.template_sources is never applied; declare it as {layer}\."
    ):
        model.model_validate({**data, **nested})


def test_the_defaults_may_set_a_prompt_and_mutations_together() -> None:
    """Only a variant's prompt replaces and skips the mutations; the defaults' is a fallback they apply to."""
    defaults = ExperimentDefaults.model_validate(
        {"initial_prompt": "p", "prompt_mutations": [{"type": "prefix", "content": "x"}]}
    )
    assert defaults.initial_prompt == "p"


def test_the_defaults_block_refuses_a_top_level_driver_and_names_the_fix() -> None:
    with pytest.raises(
        ValidationError, match=r"defaults\.driver is not a field; set defaults\.sandbox\.driver instead"
    ):
        ExperimentDefaults.model_validate({"driver": "tempdir"})


def test_the_defaults_block_takes_the_driver_under_sandbox() -> None:
    defaults = ExperimentDefaults.model_validate({"sandbox": {"driver": "docker"}})
    assert defaults.sandbox is not None
    assert defaults.sandbox.driver == "docker"


@pytest.mark.parametrize(
    ("model", "data"),
    [(ExperimentDefaults, {"nope": 1}), (ExperimentVariant, {"variant_id": "a", "nope": 1})],
    ids=["defaults", "variant"],
)
def test_both_layers_refuse_an_unknown_key(
    model: type[ExperimentDefaults | ExperimentVariant], data: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError, match="nope"):
        model.model_validate(data)


def test_prompt_mutations_validate_through_their_union() -> None:
    variant = ExperimentVariant.model_validate(
        {"variant_id": "a", "prompt_mutations": [{"type": "prefix", "content": "Think first."}]}
    )
    assert variant.prompt_mutations is not None
    assert variant.prompt_mutations[0].type == "prefix"


def test_an_unknown_prompt_mutation_type_is_rejected() -> None:
    with pytest.raises(ValidationError):
        ExperimentVariant.model_validate({"variant_id": "a", "prompt_mutations": [{"type": "reverse"}]})


def test_an_experiment_round_trips() -> None:
    built = experiment(
        defaults={"repeats": 2},
        variants=[{"variant_id": "a", "run_limits": {"max_tool_calls": 3}}],
    )
    assert ExperimentDefinition.model_validate(built.model_dump()) == built


def test_no_result_model_came_across() -> None:
    """The result classes have one home in the records; nothing re-creates them here."""
    import coder_eval.schema.inputs.experiment as module

    assert not [name for name in dir(module) if name.endswith(("Result", "Aggregate", "Summary"))]


class TestEveryRejectionBranchOfAnExperiment:
    """One case per `raise` these validators own, each asserting a distinctive phrase."""

    @pytest.mark.parametrize(
        "fields",
        [
            {"prompt_mutations": [{"type": "prefix", "content": "x"}], "initial_prompt": "p"},
        ],
        ids=["mutations+prompt"],
    )
    def test_a_variant_sets_at_most_one_prompt_source(self, fields: dict[str, Any]) -> None:
        with pytest.raises(ValidationError, match="can be provided, not multiple"):
            ExperimentVariant.model_validate({"variant_id": "v", **fields})

    def test_a_variant_initial_prompt_file_is_refused_with_its_fix(self) -> None:
        with pytest.raises(ValidationError, match="paste the file's text into initial_prompt"):
            ExperimentVariant.model_validate({"variant_id": "v", "initial_prompt_file": "p.md"})

    @pytest.mark.parametrize(
        "experiment_id",
        ["Model-Comparison", "model_comparison", "model--comparison", "-model", "model-", "", "model\n"],
        ids=["upper", "underscore", "double-dash", "leading", "trailing", "empty", "trailing-newline"],
    )
    def test_an_experiment_id_that_is_not_kebab_case_is_refused(self, experiment_id: str) -> None:
        with pytest.raises(ValidationError, match="must be kebab-case"):
            experiment(experiment_id=experiment_id)

    def test_an_experiment_needs_at_least_one_variant(self) -> None:
        with pytest.raises(ValidationError, match="at least 1 variant"):
            experiment(variants=[])

    def test_variant_ids_must_be_unique(self) -> None:
        with pytest.raises(ValidationError, match="Variant IDs must be unique"):
            experiment(variants=[{"variant_id": "v"}, {"variant_id": "v"}])
