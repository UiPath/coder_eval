"""Antigravity's own ``agent:`` fields.

The thinking default and the thinking levels, over the config class itself. The dispatch —
``type: antigravity`` resolving to this class — is the registry's, and
`tests/unit/harness/test_registry.py` pins it for every kind.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from coder_eval_antigravity.config import AntigravityAgentConfig
from coder_eval_antigravity.harness import AntigravityHarness


def test_config_dispatch_and_thinking_default() -> None:
    """Thinking defaults to ``medium``, Google's daily driver; the model is unpinned."""
    config = AntigravityAgentConfig(type="antigravity")
    assert config.thinking_level == "medium"
    assert config.model is None


@pytest.mark.parametrize("level", ["minimal", "low", "medium", "high", "xhigh"])
def test_config_accepts_valid_thinking_levels(level: str) -> None:
    assert AntigravityAgentConfig(type="antigravity", thinking_level=level).thinking_level == level  # type: ignore[arg-type]


def test_config_rejects_invalid_thinking_level() -> None:
    with pytest.raises(ValidationError):
        AntigravityAgentConfig(type="antigravity", thinking_level="ultra")  # type: ignore[arg-type]


def test_an_unknown_agent_key_is_refused() -> None:
    """The config keeps ``extra="forbid"``, so a misspelt key is an error rather than ignored."""
    with pytest.raises(ValidationError):
        AntigravityAgentConfig(type="antigravity", thinking_levle="low")  # type: ignore[call-arg]


def test_the_kind_hosts_no_in_process_tool() -> None:
    """An agent judge cannot ride this kind: `resolve/checks.py` refuses it at `plan` (arch#judges)."""
    assert AntigravityHarness.hosts_in_process_tools is False
