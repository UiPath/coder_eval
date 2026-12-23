"""Every field's merge strategy is readable off the real model, and the annotations stay inert."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel, Field

from coder_eval.schema.inputs.agent_config import BaseAgentConfig, kind_configs, parse_agent_config
from coder_eval.schema.inputs.merge_strategy import (
    APPEND_ORDER_KEY,
    MERGE_STRATEGY_KEY,
    AppendField,
    append_order_of,
    classify_annotation,
    merge_strategy_of,
)


def _strategy(model: type[BaseModel], field: str) -> str:
    return merge_strategy_of(model.model_fields[field])


def _kind(kind: str) -> type[BaseAgentConfig]:
    """One installed kind's config class, so the suite names no plugin module."""
    return kind_configs()[kind]


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        ("allowed_tools", "replace"),
        ("disallowed_tools", "replace"),
        ("plugins", "replace"),
        ("ignore_patterns", "replace"),
        ("model", "replace"),
        ("permission_mode", "replace"),
    ],
)
def test_base_agent_strategy(field: str, expected: str) -> None:
    assert _strategy(BaseAgentConfig, field) == expected


def test_claude_settings_merges_deep() -> None:
    assert _strategy(_kind("claude-code"), "claude_settings") == "deep"


def test_sdk_options_takes_the_free_form_dict_default() -> None:
    assert _strategy(_kind("claude-code"), "sdk_options") == "deep"


def test_setting_sources_is_claude_only() -> None:
    assert _strategy(_kind("claude-code"), "setting_sources") == "replace"
    assert "setting_sources" not in BaseAgentConfig.model_fields


def test_agent_round_trips_with_settings_and_sdk_options() -> None:
    config = parse_agent_config(
        type="claude-code",
        sdk_options={"effort": "low"},
        claude_settings={"permissions": {"deny": ["Read(/x/**)"]}},
        allowed_tools=["Read", "Write"],
    )
    assert _kind("claude-code").model_validate(config.model_dump()) == config


def test_the_ignore_patterns_alias_still_works() -> None:
    config = BaseAgentConfig.model_validate({"additional_ignore_patterns": ["!dist"]})
    assert config.ignore_patterns == ["!dist"]


class _Appending(BaseModel):
    forward: list[str] = AppendField(default_factory=list)
    backward: list[str] = AppendField(order="reverse", default_factory=list)
    plain: list[str] = Field(default_factory=list)


def test_append_order_defaults_to_forward() -> None:
    assert append_order_of(_Appending.model_fields["forward"]) == "forward"
    assert append_order_of(_Appending.model_fields["plain"]) == "forward"


def test_reverse_append_order_is_recorded() -> None:
    assert append_order_of(_Appending.model_fields["backward"]) == "reverse"


@pytest.mark.parametrize(
    ("key", "value", "reader"),
    [
        (MERGE_STRATEGY_KEY, "sideways", merge_strategy_of),
        (APPEND_ORDER_KEY, "sideways", append_order_of),
    ],
    ids=["strategy", "append-order"],
)
def test_a_hand_written_value_outside_the_literal_is_rejected(key: str, value: str, reader: Any) -> None:
    from pydantic import Field

    class _HandWritten(BaseModel):
        items: list[str] = Field(default_factory=list, json_schema_extra={key: value})

    with pytest.raises(ValueError, match="sideways"):
        reader(_HandWritten.model_fields["items"])


def test_classify_annotation_sees_a_nested_model() -> None:
    claude = _kind("claude-code")
    models, is_dict = classify_annotation(claude)
    assert models == [claude]
    assert is_dict is False


def test_classify_annotation_sees_a_free_form_dict() -> None:
    assert classify_annotation(dict[str, str] | None) == ([], True)


def test_classify_annotation_treats_a_list_as_a_leaf() -> None:
    assert classify_annotation(list[str]) == ([], False)


def test_classify_annotation_of_none() -> None:
    assert classify_annotation(None) == ([], False)
