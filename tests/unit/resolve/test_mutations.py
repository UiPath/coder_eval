"""Layer 4's prompt rewrites, and the lineage each records."""

from __future__ import annotations

from typing import Any

import pytest

from coder_eval.resolve.mutations import apply_prompt_overrides
from coder_eval.schema.inputs.experiment import ExperimentDefaults, ExperimentDefinition, ExperimentVariant
from coder_eval.schema.inputs.mutations import PromptPrefix, PromptReplace, PromptSuffix, PromptTemplate
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.plan import LineageEntry
from tests import factories


def _task(**kwargs: Any) -> TaskDefinition:
    return factories.task(**{"agent": {"type": "claude-code"}} | kwargs)


def _apply(task: TaskDefinition, experiment: ExperimentDefinition) -> dict[str, LineageEntry]:
    lineage: dict[str, LineageEntry] = {}
    apply_prompt_overrides(task, None, experiment, experiment.variants[0], lineage)
    return lineage


def _experiment(variant: ExperimentVariant, defaults: ExperimentDefaults | None = None) -> ExperimentDefinition:
    return ExperimentDefinition(experiment_id="test", defaults=defaults, variants=[variant])


class TestPromptMutations:
    def test_variant_prefix_mutation_applied(self) -> None:
        task = _task()
        exp = _experiment(
            ExperimentVariant(variant_id="prefixed", prompt_mutations=[PromptPrefix(content="Think step by step.")])
        )
        _apply(task, exp)
        assert task.initial_prompt == "Think step by step.\n\ngo"

    def test_variant_suffix_mutation(self) -> None:
        task = _task()
        exp = _experiment(
            ExperimentVariant(variant_id="suffixed", prompt_mutations=[PromptSuffix(content="Include type hints.")])
        )
        _apply(task, exp)
        assert task.initial_prompt == "go\n\nInclude type hints."

    def test_variant_replace_mutation(self) -> None:
        task = _task(initial_prompt="Create a Python file")
        exp = _experiment(
            ExperimentVariant(
                variant_id="replaced",
                prompt_mutations=[PromptReplace(pattern="Create", replacement="Write a minimal")],
            )
        )
        _apply(task, exp)
        assert task.initial_prompt == "Write a minimal a Python file"

    def test_variant_template_mutation(self) -> None:
        task = _task(initial_prompt="Create a {language} file")
        exp = _experiment(
            ExperimentVariant(variant_id="templated", prompt_mutations=[PromptTemplate(variables={"language": "Rust"})])
        )
        _apply(task, exp)
        assert task.initial_prompt == "Create a Rust file"

    def test_defaults_mutations_applied_before_variant(self) -> None:
        task = _task(initial_prompt="base")
        exp = _experiment(
            ExperimentVariant(variant_id="combined", prompt_mutations=[PromptSuffix(content="VARIANT")]),
            defaults=ExperimentDefaults(prompt_mutations=[PromptPrefix(content="DEFAULT")]),
        )
        _apply(task, exp)
        assert task.initial_prompt == "DEFAULT\n\nbase\n\nVARIANT"

    def test_variant_initial_prompt_overrides_task_prompt(self) -> None:
        task = _task(initial_prompt="original prompt")
        exp = _experiment(ExperimentVariant(variant_id="override", initial_prompt="completely new prompt"))
        _apply(task, exp)
        assert task.initial_prompt == "completely new prompt"

    def test_variant_initial_prompt_skips_defaults_mutations(self) -> None:
        task = _task(initial_prompt="original")
        exp = _experiment(
            ExperimentVariant(variant_id="override", initial_prompt="replacement"),
            defaults=ExperimentDefaults(prompt_mutations=[PromptPrefix(content="THIS SHOULD NOT APPEAR")]),
        )
        _apply(task, exp)
        assert task.initial_prompt == "replacement"

    def test_no_mutations_preserves_prompt(self) -> None:
        task = _task(initial_prompt="unchanged prompt")
        lineage = _apply(task, _experiment(ExperimentVariant(variant_id="baseline")))
        assert task.initial_prompt == "unchanged prompt"
        assert "initial_prompt" not in lineage

    def test_multiple_mutations_compose(self) -> None:
        task = _task(initial_prompt="Create a file")
        exp = _experiment(
            ExperimentVariant(
                variant_id="multi",
                prompt_mutations=[
                    PromptPrefix(content="STEP1", separator=": "),
                    PromptReplace(pattern="file", replacement="script"),
                    PromptSuffix(content="STEP3", separator=". "),
                ],
            )
        )
        _apply(task, exp)
        assert task.initial_prompt == "STEP1: Create a script. STEP3"

    def test_prompt_mutation_lineage_tracking(self) -> None:
        task = _task(initial_prompt="base")
        exp = _experiment(ExperimentVariant(variant_id="tracked", prompt_mutations=[PromptPrefix(content="pre")]))
        lineage = _apply(task, exp)
        entry = lineage["initial_prompt"]
        assert entry.source == "mutation"
        assert entry.value == "(mutated)"
        assert entry.source_detail == "1 ops (prefix) from variant 'tracked'"

    def test_lineage_detail_names_both_sources_in_order(self) -> None:
        task = _task(initial_prompt="base")
        exp = _experiment(
            ExperimentVariant(variant_id="both", prompt_mutations=[PromptSuffix(content="s")]),
            defaults=ExperimentDefaults(prompt_mutations=[PromptPrefix(content="p")]),
        )
        lineage = _apply(task, exp)
        assert lineage["initial_prompt"].source_detail == (
            "2 ops (prefix, suffix) from experiment-defaults + variant 'both'"
        )

    def test_variant_initial_prompt_lineage(self) -> None:
        task = _task(initial_prompt="original")
        lineage = _apply(task, _experiment(ExperimentVariant(variant_id="override", initial_prompt="new")))
        entry = lineage["initial_prompt"]
        assert entry.source == "variant"
        assert entry.value == "(overridden)"
        assert entry.source_detail == "initial_prompt override"

    def test_regex_replace_mutation(self) -> None:
        task = _task(initial_prompt="version 123 build 456")
        exp = _experiment(
            ExperimentVariant(
                variant_id="regex",
                prompt_mutations=[PromptReplace(pattern=r"\d+", replacement="N", regex=True)],
            )
        )
        _apply(task, exp)
        assert task.initial_prompt == "version N build N"

    def test_mutations_without_a_prompt_raise(self) -> None:
        task = _task(agent={"type": "none"}, initial_prompt=None)
        exp = _experiment(ExperimentVariant(variant_id="mutating", prompt_mutations=[PromptPrefix(content="pre")]))
        with pytest.raises(ValueError, match="prompt_mutations rewrite initial_prompt, and task 'smoke' has none"):
            _apply(task, exp)

    def test_no_mutations_and_no_prompt_is_a_noop(self) -> None:
        task = _task(agent={"type": "none"}, initial_prompt=None)
        lineage = _apply(task, _experiment(ExperimentVariant(variant_id="plain")))
        assert task.initial_prompt is None
        assert lineage == {}


class TestTheDefaultsPromptFallback:
    """A defaults ``initial_prompt`` fills a prompt-less task; the task's and the variant's win."""

    @staticmethod
    def _apply_with(
        task: TaskDefinition,
        *,
        default: ExperimentDefaults | None = None,
        defaults: ExperimentDefaults | None = None,
        variant: ExperimentVariant | None = None,
    ) -> dict[str, LineageEntry]:
        experiment = _experiment(variant or ExperimentVariant(variant_id="v"), defaults)
        lineage: dict[str, LineageEntry] = {}
        apply_prompt_overrides(task, default, experiment, experiment.variants[0], lineage)
        return lineage

    def test_the_experiment_defaults_prompt_fills_a_prompt_less_task(self) -> None:
        task = _task(initial_prompt=None)
        lineage = self._apply_with(task, defaults=ExperimentDefaults(initial_prompt="from defaults"))
        assert task.initial_prompt == "from defaults"
        assert lineage["initial_prompt"] == LineageEntry(value="(defaulted)", source="experiment-defaults")

    def test_the_default_yaml_prompt_fills_it_when_the_experiment_sets_none(self) -> None:
        task = _task(initial_prompt=None)
        lineage = self._apply_with(task, default=ExperimentDefaults(initial_prompt="from default.yaml"))
        assert task.initial_prompt == "from default.yaml"
        assert lineage["initial_prompt"] == LineageEntry(value="(defaulted)", source="default")

    def test_the_experiment_defaults_beat_default_yaml(self) -> None:
        task = _task(initial_prompt=None)
        self._apply_with(
            task,
            default=ExperimentDefaults(initial_prompt="from default.yaml"),
            defaults=ExperimentDefaults(initial_prompt="from defaults"),
        )
        assert task.initial_prompt == "from defaults"

    def test_the_task_prompt_wins_and_records_nothing(self) -> None:
        task = _task(initial_prompt="mine")
        lineage = self._apply_with(task, defaults=ExperimentDefaults(initial_prompt="from defaults"))
        assert task.initial_prompt == "mine"
        assert lineage == {}

    def test_the_variant_prompt_wins_over_the_fallback(self) -> None:
        task = _task(initial_prompt=None)
        lineage = self._apply_with(
            task,
            defaults=ExperimentDefaults(initial_prompt="from defaults"),
            variant=ExperimentVariant(variant_id="v", initial_prompt="from the variant"),
        )
        assert task.initial_prompt == "from the variant"
        assert lineage["initial_prompt"].source == "variant"

    def test_the_mutations_apply_to_the_defaulted_prompt(self) -> None:
        task = _task(initial_prompt=None)
        lineage = self._apply_with(
            task,
            defaults=ExperimentDefaults(initial_prompt="base", prompt_mutations=[PromptPrefix(content="pre")]),
            variant=ExperimentVariant(variant_id="v", prompt_mutations=[PromptSuffix(content="post")]),
        )
        assert task.initial_prompt == "pre\n\nbase\n\npost"
        assert lineage["initial_prompt"].source == "mutation"
        assert (
            lineage["initial_prompt"].source_detail == "2 ops (prefix, suffix) from experiment-defaults + variant 'v'"
        )
