"""`OpenCodeAgentConfig`: its defaults, its round trip and what it refuses.

There is no `require_token_telemetry`: the reducer refuses a `STEP` generation
whose ``output`` or ``uncached_input`` is unmeasured, so a stream that carried no token counts is
already a crashed turn and the field said the same thing again where a task could switch it off
(arch#opencode-and-pi). `test_the_deleted_telemetry_switch_is_gone` is what keeps it gone.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from coder_eval_opencode.config import OpenCodeAgentConfig
from coder_eval_opencode.harness import OpenCodeHarness


def test_it_validates_with_its_defaults() -> None:
    config = OpenCodeAgentConfig(type="opencode")
    assert config.type == "opencode"
    assert config.pure is True
    assert config.variant is None


def test_it_round_trips_through_model_dump() -> None:
    config = OpenCodeAgentConfig(type="opencode", model="deepseek/deepseek-v4-pro", variant="high", pure=False)
    restored = OpenCodeAgentConfig.model_validate(config.model_dump())
    assert restored == config
    assert (restored.model, restored.variant, restored.pure) == ("deepseek/deepseek-v4-pro", "high", False)


def test_an_unknown_extra_field_is_refused() -> None:
    with pytest.raises(ValidationError):
        OpenCodeAgentConfig(type="opencode", not_a_field=1)  # type: ignore[call-arg]


def test_the_deleted_telemetry_switch_is_gone() -> None:
    """A task that still sets it is refused, rather than quietly switching nothing off."""
    assert "require_token_telemetry" not in OpenCodeAgentConfig.model_fields
    with pytest.raises(ValidationError):
        OpenCodeAgentConfig(type="opencode", require_token_telemetry=False)  # type: ignore[call-arg]


def test_the_kind_hosts_no_in_process_tool() -> None:
    """An agent judge cannot ride this kind: `resolve/checks.py` refuses it at `plan` (arch#judges)."""
    assert OpenCodeHarness.hosts_in_process_tools is False
