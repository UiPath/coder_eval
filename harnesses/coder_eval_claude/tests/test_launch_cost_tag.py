"""The one `ANTHROPIC_CUSTOM_HEADERS` line a gateway attempt sends (ADR 0008).

Claude Code forwards that variable's header block on every provider call, and the LiteLLM proxy
reads the tag back out of it. The value is rendered by the SPI, never spelled here, so a change
to the grammar cannot leave the plugin sending the old one.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable

from coder_eval.spi import CostTag, LaunchSpec, LiteLLMRoute, ReplicateKey
from coder_eval_claude.launch import overlay


TAG = CostTag(
    run_id="2026-03-05_10-00-00",
    key=ReplicateKey(variant_id="default", task_id="hello", replicate=1),
    nonce="0123abcd",
    turn=1,
    attempt=2,
)

Spec = Callable[..., LaunchSpec]


def _tagged(spec: Spec, *, isolation: str = "none") -> LaunchSpec:
    return dataclasses.replace(spec(route=LiteLLMRoute(), isolation=isolation), cost_tag=TAG, attempt=TAG.attempt)


def test_the_header_line_is_the_spi_rendering_of_the_tag(spec: Spec) -> None:
    header, value = TAG.header()
    assert overlay(_tagged(spec))["ANTHROPIC_CUSTOM_HEADERS"] == f"{header}: {value}"
    assert value == "run=2026-03-05_10-00-00;key=default/hello/1;nonce=0123abcd;turn=1;attempt=2"


def test_a_spec_without_a_tag_sends_no_header(spec: Spec) -> None:
    assert "ANTHROPIC_CUSTOM_HEADERS" not in overlay(spec(route=LiteLLMRoute()))


def test_under_a_container_the_header_is_one_line_an_env_file_can_carry(spec: Spec) -> None:
    """``--env-file`` refuses a newline; `cost_tag` refuses CR and LF, so the line always fits."""
    line = overlay(_tagged(spec, isolation="container"))["ANTHROPIC_CUSTOM_HEADERS"]
    assert "\n" not in line
    assert "\r" not in line
    assert line.isascii()
