"""`FreehandAgentConfig`: its defaults and what it refuses."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from coder_eval_freehand.config import FreehandAgentConfig


def test_the_defaults_are_the_anthropic_provider_and_no_permission_mode() -> None:
    """The contract honours no permission mode, so an unset field records none."""
    config = FreehandAgentConfig(type="freehand")
    assert config.provider == "anthropic"
    assert config.permission_mode is None


@pytest.mark.parametrize("provider", ["anthropic", "openai"])
def test_each_provider_freehand_has_a_flag_for_is_accepted(provider: str) -> None:
    assert FreehandAgentConfig(type="freehand", provider=provider).provider == provider  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "fields",
    [{"provider": "gemini"}, {"provider": "openai-responses"}, {"not_a_field": 1}],
    ids=["unknown-provider", "the-cli-flag-value", "unknown-key"],
)
def test_a_value_freehand_cannot_launch_is_refused(fields: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        FreehandAgentConfig(type="freehand", **fields)
