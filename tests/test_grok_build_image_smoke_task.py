"""The Grok Build image smoke task loads offline, ships its PNG, and turns the image move on for Bedrock."""

from __future__ import annotations

import re
from pathlib import Path

from coder_eval.models import FileMatchesRegexCriterion, GrokBuildAgentConfig
from coder_eval.orchestration.overrides import apply_overrides
from coder_eval.orchestration.task_loader import load_task


_TASK = Path("tasks/grok_build_image_smoke_test.yaml")
_PNG = Path("templates/grok-build-image/code.png")
_BEDROCK_URL = "https://bedrock-runtime.us-east-2.amazonaws.com/openai/v1"


def test_task_loads_and_resolves_to_grok_build_agent_config() -> None:
    task, _raw = load_task(_TASK)
    assert task.task_id == "grok_build_image_smoke_test"
    assert isinstance(task.agent, GrokBuildAgentConfig)
    assert task.agent.base_url is None
    assert [c.type for c in task.success_criteria] == ["file_matches_regex", "command_executed"]


def test_not_in_ci_e2e_bucket() -> None:
    task, _raw = load_task(_TASK)
    assert "grok-build" in task.tags
    assert "smoke-pass" not in task.tags


def test_the_template_ships_a_png() -> None:
    assert _PNG.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert b"PELICAN" not in _PNG.read_bytes()


def test_the_answer_pattern_accepts_only_the_image_text() -> None:
    task, _raw = load_task(_TASK)
    criterion = task.success_criteria[0]
    assert isinstance(criterion, FileMatchesRegexCriterion)
    pattern = re.compile(criterion.pattern, criterion.flags)
    for answer in ("PELICAN 4729", "PELICAN 4729\n", '"PELICAN 4729"'):
        assert pattern.search(answer), answer
    for answer in ("", "PELICAN", "4729", "PELICAN 4728", "The text is PELICAN 4729"):
        assert not pattern.search(answer), answer


def test_bedrock_overrides_turn_the_image_move_on() -> None:
    task, _raw = load_task(_TASK)
    apply_overrides(
        task,
        {
            "agent.model": "us.xai.grok-4.7",
            "agent.base_url": _BEDROCK_URL,
            "agent.api_key_env": "AWS_BEARER_TOKEN_BEDROCK",
        },
    )
    assert isinstance(task.agent, GrokBuildAgentConfig)
    assert task.agent.tool_image_upstream() is not None
    assert task.agent.egress_hosts({}) == ("bedrock-runtime.us-east-2.amazonaws.com:443",)
