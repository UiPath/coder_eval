"""`DelegateAgentConfig`: its three fields, their defaults and what it refuses."""

from __future__ import annotations

from typing import Any, get_args

import pytest
from pydantic import ValidationError

from coder_eval_uipath.delegate.config import DelegateAgentConfig, DelegateEffort


EFFORTS = ["low", "medium", "high", "xhigh", "max"]
"""The values the SDK accepts."""


def test_the_defaults_send_no_effort_and_no_computer_use() -> None:
    config = DelegateAgentConfig(type="delegate")
    assert (config.effort, config.project_id, config.enable_computer_use) == (None, None, False)


def test_it_round_trips_through_model_dump() -> None:
    config = DelegateAgentConfig(
        type="delegate", model="gpt_5_6_luna", effort="high", project_id="p-1", enable_computer_use=True
    )
    assert DelegateAgentConfig.model_validate(config.model_dump()) == config


@pytest.mark.parametrize("effort", EFFORTS)
def test_each_effort_the_sdk_accepts_validates(effort: str) -> None:
    assert DelegateAgentConfig(type="delegate", effort=effort).effort == effort  # type: ignore[arg-type]


def test_the_effort_literal_is_exactly_the_sdk_values() -> None:
    assert list(get_args(DelegateEffort.__value__)) == EFFORTS


def test_an_effort_the_sdk_does_not_accept_is_refused() -> None:
    with pytest.raises(ValidationError):
        DelegateAgentConfig(type="delegate", effort="extreme")  # type: ignore[arg-type]


@pytest.mark.parametrize("field", ["session_id", "not_a_field"])
def test_an_unknown_field_is_refused(field: str) -> None:
    """``session_id`` is refused: replicates would share one backend conversation."""
    fields: dict[str, Any] = {field: "x"}
    with pytest.raises(ValidationError):
        DelegateAgentConfig(type="delegate", **fields)


def test_the_type_must_be_delegate() -> None:
    with pytest.raises(ValidationError):
        DelegateAgentConfig(type="pi")  # type: ignore[arg-type]
