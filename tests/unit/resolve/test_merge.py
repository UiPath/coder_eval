"""The generic merge resolver, in isolation.

The pure engine is driven with synthetic models carrying explicit strategies, so it does not
depend on the production annotations. ``resolve_root``, ``validate_paths`` and the union
derivation run against the real ``agent`` / ``run_limits`` / ``sandbox`` roots.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, Field

from coder_eval.resolve.merge import (
    Layer,
    MergeError,
    _field_of,
    _matching_models,
    _root_model_types,
    merge_layers,
    resolve_root,
    validate_paths,
)
from coder_eval.schema.inputs.agent_config import BaseAgentConfig, kind_configs
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.inputs.merge_strategy import (
    AppendField,
    append_order_of,
    classify_annotation,
    merge_strategy_of,
)
from coder_eval.schema.records.plan import LineageEntry, LineageSource
from coder_eval_claude.config import ClaudeCodeAgentConfig


class _Nested(BaseModel):
    model_config = ConfigDict(extra="forbid")

    network: str = "bridge"
    extras: list[str] = AppendField(default_factory=list)
    tags: list[str] = Field(default_factory=list)


class _Root(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str | None = None
    nested: _Nested | None = None
    opts: dict[str, Any] = Field(default_factory=dict)
    tools: list[str] = Field(default_factory=list)
    appended: list[str] = AppendField(default_factory=list)
    appended_rev: list[str] = AppendField(order="reverse", default_factory=list)


def _layer(source: LineageSource, patch: dict[str, Any], **kw: Any) -> Layer:
    return Layer(source=source, patch=patch, **kw)


class TestStrategyReader:
    def test_explicit_annotation_wins(self) -> None:
        assert merge_strategy_of(_Nested.model_fields["extras"]) == "append"
        assert merge_strategy_of(_Nested.model_fields["tags"]) == "replace"
        assert merge_strategy_of(_Root.model_fields["opts"]) == "deep"

    def test_unannotated_nested_model_is_deep(self) -> None:
        assert merge_strategy_of(_Root.model_fields["nested"]) == "deep"

    def test_unannotated_free_form_dict_is_deep(self) -> None:
        assert merge_strategy_of(ClaudeCodeAgentConfig.model_fields["sdk_options"]) == "deep"

    def test_unannotated_list_is_replace(self) -> None:
        assert merge_strategy_of(RunLimits.model_fields["max_tool_calls"]) == "replace"
        assert merge_strategy_of(ClaudeCodeAgentConfig.model_fields["allowed_tools"]) == "replace"

    def test_append_order_reader(self) -> None:
        assert append_order_of(_Root.model_fields["appended"]) == "forward"
        assert append_order_of(_Root.model_fields["appended_rev"]) == "reverse"
        assert append_order_of(_Root.model_fields["tools"]) == "forward"

    def test_scalar_is_replace(self) -> None:
        assert merge_strategy_of(_Root.model_fields["model"]) == "replace"

    def test_classify_optional_model_and_str_dict_union(self) -> None:
        models, free = classify_annotation(_Root.model_fields["nested"].annotation)
        assert models == [_Nested]
        assert free is False
        _models2, free2 = classify_annotation(ClaudeCodeAgentConfig.model_fields["claude_settings"].annotation)
        assert free2 is True


class TestMergeLayersReplace:
    def test_last_layer_wins_and_lineage_records_winner(self) -> None:
        lineage: dict[str, LineageEntry] = {}
        merged = merge_layers(
            (_Root,),
            [_layer("task", {"model": "a"}), _layer("variant", {"model": "b"})],
            lineage_root="root",
            lineage=lineage,
        )
        assert merged["model"] == "b"
        assert lineage["root.model"].source == "variant"
        assert lineage["root.model"].value == "b"


class TestMergeLayersDeepModel:
    def test_nested_fields_merge_by_their_strategies(self) -> None:
        merged = merge_layers(
            (_Root,),
            [
                _layer("task", {"nested": {"network": "bridge", "extras": ["A"], "tags": ["x"]}}),
                _layer("variant", {"nested": {"network": "none", "extras": ["B"], "tags": ["y"]}}),
            ],
            lineage_root="root",
        )
        assert merged["nested"]["network"] == "none"
        assert merged["nested"]["extras"] == ["A", "B"]
        assert merged["nested"]["tags"] == ["y"]

    def test_sibling_key_preserved_across_layers(self) -> None:
        merged = merge_layers(
            (_Root,),
            [_layer("task", {"nested": {"network": "host"}}), _layer("variant", {"nested": {"extras": ["B"]}})],
            lineage_root="root",
        )
        assert merged["nested"]["network"] == "host"
        assert merged["nested"]["extras"] == ["B"]

    def test_deep_model_lineage_is_coarse_single_entry(self) -> None:
        lineage: dict[str, LineageEntry] = {}
        merge_layers(
            (_Root,),
            [_layer("task", {"nested": {"network": "host"}}), _layer("variant", {"nested": {"extras": ["B"]}})],
            lineage_root="root",
            lineage=lineage,
        )
        assert "root.nested" in lineage
        assert lineage["root.nested"].source == "variant"
        assert not any(k.startswith("root.nested.") for k in lineage)

    def test_unknown_nested_key_raises_with_suggestion(self) -> None:
        with pytest.raises(MergeError) as ei:
            merge_layers((_Root,), [_layer("variant", {"nested": {"netwrok": "none"}})], lineage_root="root")
        assert "netwrok" in str(ei.value)
        assert "root.nested" in str(ei.value)
        assert ei.value.suggestion == "network"

    def test_non_dict_replaces_nested_model_wholesale(self) -> None:
        merged = merge_layers(
            (_Root,),
            [_layer("task", {"nested": {"network": "host", "extras": ["A"]}}), _layer("variant", {"nested": None})],
            lineage_root="root",
        )
        assert merged["nested"] is None


class TestMergeLayersDeepDict:
    def test_result_does_not_alias_input_patch_leaves(self) -> None:
        shared_patch: dict[str, Any] = {"opts": {"nested": {"budget": 1000}, "tags": ["a"]}}
        merged = merge_layers((_Root,), [_layer("variant", shared_patch)], lineage_root="root")
        merged["opts"]["nested"]["budget"] = 99999
        merged["opts"]["tags"].append("b")
        assert shared_patch["opts"]["nested"]["budget"] == 1000
        assert shared_patch["opts"]["tags"] == ["a"]

    def test_recursive_merge_preserves_siblings(self) -> None:
        merged = merge_layers(
            (_Root,),
            [
                _layer("task", {"opts": {"a": 1, "shape": {"x": 1, "y": 2}}}),
                _layer("variant", {"opts": {"b": 2, "shape": {"y": 9}}}),
            ],
            lineage_root="root",
        )
        assert merged["opts"]["a"] == 1
        assert merged["opts"]["b"] == 2
        assert merged["opts"]["shape"] == {"x": 1, "y": 9}

    def test_deep_dict_lineage_per_top_level_leaf(self) -> None:
        lineage: dict[str, LineageEntry] = {}
        merge_layers(
            (_Root,),
            [_layer("task", {"opts": {"a": 1}}), _layer("variant", {"opts": {"b": 2}})],
            lineage_root="root",
            lineage=lineage,
        )
        assert lineage["root.opts.a"].source == "task"
        assert lineage["root.opts.b"].source == "variant"


class TestMergeLayersAppend:
    def test_concatenation_in_layer_order(self) -> None:
        merged = merge_layers(
            (_Root,),
            [
                _layer("default", {"appended": ["A"]}),
                _layer("task", {"appended": ["B"]}),
                _layer("variant", {"appended": ["C"]}),
            ],
            lineage_root="root",
        )
        assert merged["appended"] == ["A", "B", "C"]

    def test_lineage_at_field_path_records_highest_contributor(self) -> None:
        lineage: dict[str, LineageEntry] = {}
        merge_layers(
            (_Root,),
            [_layer("task", {"appended": ["A"]}), _layer("variant", {"appended": ["B"]})],
            lineage_root="root",
            lineage=lineage,
        )
        assert lineage["root.appended"].source == "variant"
        assert lineage["root.appended"].value == ["A", "B"]

    def test_inputs_not_mutated(self) -> None:
        a = ["A"]
        b = ["B"]
        merge_layers(
            (_Root,), [_layer("task", {"appended": a}), _layer("variant", {"appended": b})], lineage_root="root"
        )
        assert a == ["A"]
        assert b == ["B"]

    def test_reverse_append_puts_higher_layer_first(self) -> None:
        merged = merge_layers(
            (_Root,),
            [_layer("default", {"appended_rev": ["A"]}), _layer("task", {"appended_rev": ["B"]})],
            lineage_root="root",
        )
        assert merged["appended_rev"] == ["B", "A"]

    def test_non_list_under_append_raises(self) -> None:
        with pytest.raises(MergeError, match="expected a list for append-strategy"):
            merge_layers((_Root,), [_layer("task", {"appended": "oops"})], lineage_root="root")

    def test_none_under_append_is_noop(self) -> None:
        merged = merge_layers(
            (_Root,),
            [_layer("cli", {"appended": None}, record_lineage=False), _layer("variant", {"appended": ["B"]})],
            lineage_root="root",
        )
        assert merged["appended"] == ["B"]


class TestLineageSeed:
    def test_record_lineage_false_contributes_values_only(self) -> None:
        lineage: dict[str, LineageEntry] = {"root.model": LineageEntry(value="from-lower", source="task")}
        merged = merge_layers(
            (_Root,),
            [
                _layer("cli", {"model": "seeded", "tools": ["X"]}, record_lineage=False),
                _layer("cli", {"tools": ["Y"]}),
            ],
            lineage_root="root",
            lineage=lineage,
        )
        assert merged["model"] == "seeded"
        assert merged["tools"] == ["Y"]
        assert lineage["root.model"].source == "task"
        assert lineage["root.tools"].source == "cli"


class TestUnknownKey:
    def test_unknown_key_raises_with_suggestion(self) -> None:
        with pytest.raises(MergeError, match="did you mean 'model'"):
            merge_layers((_Root,), [_layer("task", {"modle": "x"})], lineage_root="root")

    def test_empty_layers(self) -> None:
        assert merge_layers((_Root,), [], lineage_root="root") == {}

    def test_an_experiment_layer_removed_key_gives_its_hint(self) -> None:
        with pytest.raises(
            MergeError, match=re.escape("context_window is not a field; no task field sets the compact window.")
        ) as caught:
            resolve_root("agent", [_layer("experiment-defaults", {"type": "claude-code", "context_window": 1000})])
        assert "did you mean" not in str(caught.value)

    def test_a_removed_key_under_a_nested_model_gives_its_hint(self) -> None:
        with pytest.raises(MergeError, match=re.escape("egress_allowlist is not a field; 0.20 has no egress proxy.")):
            validate_paths(["sandbox.docker.egress_allowlist"])

    def test_a_kind_hint_never_answers_for_every_kind(self) -> None:
        """The merge does not know the kind, so a key that only a kind removed gets the generic error."""
        with pytest.raises(MergeError, match="unknown field 'tool_output_token_limit' under 'agent'") as caught:
            validate_paths(["agent.tool_output_token_limit"])
        assert "codex" not in str(caught.value)


class TestUnionDerivation:
    def test_agent_resolves_to_all_members_including_claude_only_field(self) -> None:
        agent = resolve_root("agent", [_layer("task", {"type": "claude-code", "sdk_options": {"effort": "low"}})])
        assert agent.sdk_options == {"effort": "low"}  # type: ignore[attr-defined]

    def test_no_hardcoded_union_tuple(self) -> None:
        """The members come from the one kind map, not a literal tuple in this module."""
        assert _root_model_types("agent") == (*kind_configs().values(), BaseAgentConfig)

    def test_every_builtin_kind_is_a_member(self) -> None:
        members = {m.__name__ for m in _root_model_types("agent")}
        assert {c.__name__ for c in kind_configs().values()} <= members


class TestResolveRoot:
    def test_run_limits_field_merge_survives_unset_keys(self) -> None:
        rl = resolve_root(
            "run_limits",
            [_layer("experiment-defaults", {"turn_timeout": 60}), _layer("variant", {"task_timeout": 120})],
        )
        assert isinstance(rl, RunLimits)
        assert rl.turn_timeout == 60
        assert rl.task_timeout == 120

    def test_run_limits_empty_returns_none(self) -> None:
        assert resolve_root("run_limits", [_layer("cli", {}, record_lineage=False)]) is None

    def test_unknown_root_raises(self) -> None:
        with pytest.raises(MergeError, match="unknown override root"):
            resolve_root("bogus", [])  # type: ignore[arg-type]


class TestValidatePaths:
    @pytest.mark.parametrize(
        "path",
        [
            "agent.model",
            "agent.permission_mode",
            "run_limits.max_tool_calls",
            "sandbox.driver",
            "sandbox.docker.network",
            "agent.sdk_options.effort",
            "agent.sdk_options.anything.nested",
        ],
    )
    def test_happy_paths(self, path: str) -> None:
        validate_paths([path])

    def test_unknown_root(self) -> None:
        with pytest.raises(MergeError, match="unknown override root 'foo'"):
            validate_paths(["foo.bar"])

    def test_root_only_rejected(self) -> None:
        with pytest.raises(MergeError, match="must target a field"):
            validate_paths(["agent"])

    def test_typo_suggests_field(self) -> None:
        with pytest.raises(MergeError, match="did you mean 'model'"):
            validate_paths(["agent.modle"])

    def test_extra_segment_past_scalar(self) -> None:
        with pytest.raises(MergeError, match="scalar or list leaf"):
            validate_paths(["agent.model.x"])


class _First(BaseModel):
    shared: int = 1
    only_first: int = 0


class _Second(BaseModel):
    shared: str = "two"


class TestTheFieldLookup:
    def test_every_matching_model_in_order(self) -> None:
        assert _matching_models("shared", (_First, _Second), "ctx") == (_First, _Second)
        assert _matching_models("only_first", (_Second, _First), "ctx") == (_First,)

    def test_the_first_match_gives_the_field(self) -> None:
        assert _field_of("shared", (_Second, _First), "ctx") is _Second.model_fields["shared"]

    def test_no_match_is_an_unknown_key(self) -> None:
        with pytest.raises(MergeError, match="absent"):
            _matching_models("absent", (_First, _Second), "ctx")
        with pytest.raises(MergeError, match="absent"):
            _field_of("absent", (_First, _Second), "ctx")


class TestNullIsAbsent:
    """A ``null`` of a `NULL_IS_ABSENT` key in any layer is skipped: no value, no lineage."""

    def test_a_null_permission_mode_keeps_the_lower_layers_value_and_names_no_layer(self) -> None:
        lineage: dict[str, LineageEntry] = {}
        merged = merge_layers(
            (ClaudeCodeAgentConfig,),
            [_layer("task", {"permission_mode": "plan"}), _layer("variant", {"permission_mode": None})],
            lineage_root="agent",
            lineage=lineage,
        )
        assert merged["permission_mode"] == "plan"
        assert lineage["agent.permission_mode"].source == "task"

    def test_a_null_with_no_lower_layer_sets_nothing(self) -> None:
        merged = merge_layers(
            (ClaudeCodeAgentConfig,), [_layer("cli", {"permission_mode": None})], lineage_root="agent"
        )
        assert "permission_mode" not in merged
