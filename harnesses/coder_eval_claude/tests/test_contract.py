"""The SDK facts the host keeps without importing the SDK, held to the pinned SDK itself."""

from __future__ import annotations

import dataclasses

import claude_agent_sdk
from claude_agent_sdk import ClaudeAgentOptions

from coder_eval_claude.config import FRAMEWORK_OWNED_SDK_FIELDS
from coder_eval_claude.contract import SDK_OPTION_FIELDS
from coder_eval_claude.launch import PINNED_SDK_VERSION


def test_the_option_fields_are_the_pinned_sdks() -> None:
    """`preflight` refuses an ``sdk_options`` key with this list, so it must be the SDK's own."""
    assert {field.name for field in dataclasses.fields(ClaudeAgentOptions)} == SDK_OPTION_FIELDS


def test_every_framework_owned_key_is_an_sdk_field() -> None:
    """A denylisted name that is no SDK field would refuse nothing."""
    assert FRAMEWORK_OWNED_SDK_FIELDS <= SDK_OPTION_FIELDS


def test_the_installed_sdk_is_the_pin() -> None:
    """The adapter reads `_build_command`, a private method of this release."""
    assert claude_agent_sdk.__version__ == PINNED_SDK_VERSION, "re-verify `_build_command` before bumping"
