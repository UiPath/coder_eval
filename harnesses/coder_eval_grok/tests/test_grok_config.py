"""`GrokAgentConfig`: the efforts it accepts and what it refuses."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from coder_eval_grok.config import GrokAgentConfig
from coder_eval_grok.harness import GrokHarness


@pytest.mark.parametrize(
    ("effort", "accepted"),
    [*((tier, True) for tier in ("none", "minimal", "low", "medium", "high", "xhigh", "max")), ("ultra", False)],
)
def test_effort_takes_only_the_tiers_grok_accepts(effort: str, accepted: bool) -> None:
    """``ultra`` is a Codex tier, which grok 1.0.112 refuses."""
    if accepted:
        assert GrokAgentConfig(type="grok-build", effort=effort).effort == effort  # type: ignore[arg-type]
    else:
        with pytest.raises(ValidationError):
            GrokAgentConfig(type="grok-build", effort=effort)  # type: ignore[arg-type]


def test_no_effort_is_the_default() -> None:
    assert GrokAgentConfig(type="grok-build").effort is None


def test_the_kind_names_its_own_config() -> None:
    assert GrokHarness.config_model is GrokAgentConfig


def test_an_unknown_extra_field_is_refused() -> None:
    with pytest.raises(ValidationError):
        GrokAgentConfig(type="grok-build", not_a_field=1)  # type: ignore[call-arg]
