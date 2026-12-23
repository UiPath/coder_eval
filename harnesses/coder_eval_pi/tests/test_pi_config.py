"""`PiAgentConfig`: its defaults, its round trip and what it refuses.

The harness kinds come from the entry-point registry (ADR 0003#entry-points-one-list), so no case here
names a kind enum or a hand-written config union.
"""

from __future__ import annotations

from typing import get_args

import pytest
from pydantic import ValidationError

from coder_eval_pi.config import PiAgentConfig, PiThinkingLevel
from coder_eval_pi.harness import PiHarness


LEVELS = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
"""Pi's reasoning efforts, wider than any other kind's."""


def test_it_validates_with_its_defaults() -> None:
    config = PiAgentConfig(type="pi")
    assert config.type == "pi"
    assert config.thinking_level == "medium"


def test_it_round_trips_through_model_dump() -> None:
    config = PiAgentConfig(type="pi", model="openrouter/moonshotai/kimi-k3", thinking_level="high")
    restored = PiAgentConfig.model_validate(config.model_dump())
    assert restored == config
    assert restored.model == "openrouter/moonshotai/kimi-k3"
    assert restored.thinking_level == "high"


@pytest.mark.parametrize("level", LEVELS)
def test_all_seven_thinking_levels_validate(level: str) -> None:
    assert PiAgentConfig(type="pi", thinking_level=level).thinking_level == level  # type: ignore[arg-type]


def test_the_thinking_level_literal_has_exactly_seven_values() -> None:
    assert set(get_args(PiThinkingLevel.__value__)) == set(LEVELS)


def test_an_invalid_thinking_level_is_refused() -> None:
    with pytest.raises(ValidationError):
        PiAgentConfig(type="pi", thinking_level="ultra")  # type: ignore[arg-type]


def test_an_unknown_extra_field_is_refused() -> None:
    with pytest.raises(ValidationError):
        PiAgentConfig(type="pi", not_a_field=1)  # type: ignore[call-arg]


def test_the_kind_hosts_no_in_process_tool() -> None:
    """An agent judge cannot ride this kind: `resolve/checks.py` refuses it at `plan` (arch#judges)."""
    assert PiHarness.hosts_in_process_tools is False
