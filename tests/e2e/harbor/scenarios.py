"""The Harbor E2E scenarios: each task file and the credentials it needs."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


REPO = Path(__file__).resolve().parents[3]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
AGENT_CREDENTIALS = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "AWS_BEARER_TOKEN_BEDROCK")
JUDGE_CREDENTIALS = ("ANTHROPIC_API_KEY",)
"""A direct judge needs an API key; the OAuth token drives the agent only."""


@dataclass(frozen=True)
class Scenario:
    """One task to round-trip through Harbor. ``credentials``: any one of them must be set."""

    name: str
    task_file: Path
    credentials: tuple[str, ...] = ()


SCENARIOS = (
    Scenario("agentless", FIXTURES / "agentless.yaml"),
    Scenario("baseline", FIXTURES / "docker_baseline.yaml", AGENT_CREDENTIALS),
    Scenario("llm_judge", FIXTURES / "llm_judge.yaml", JUDGE_CREDENTIALS),
    Scenario("docker_custom_image", FIXTURES / "byod.yaml", AGENT_CREDENTIALS),
    Scenario("template_sources", FIXTURES / "template_sources.yaml", AGENT_CREDENTIALS),
    Scenario("trajectory_criteria", FIXTURES / "trajectory_criteria.yaml", AGENT_CREDENTIALS),
)
