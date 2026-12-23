"""What a live judge needs: a route with a real credential behind it, and a graded workspace.

The credential helpers are the harness suite's (`tests/live/harness/conftest.py`), so a judge
route skips with the same reason a harness kind does. The routes are the three the judge can
ride: the LiteLLM library on the Codex gateway (`CODEX_*`, the cheapest vendor model), the
Anthropic direct endpoint (`ANTHROPIC_API_KEY`) and Bedrock (`AWS_BEARER_TOKEN_BEDROCK` and
`AWS_REGION`). Each is asserted only where its credential exists; a missing one skips naming it.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import EnvSpec
from coder_eval.env.workspace import EnvWorkspace
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.routing import ApiRoute, BedrockRoute, DirectRoute, LiteLLMRoute
from coder_eval.schema.inputs.sandbox import SandboxConfig
from tests.live.gates import skip_unmet
from tests.live.harness.conftest import (
    CODEX,
    CODEX_ENDPOINT,
    LIVE_KINDS,
    credential_present,
    host_home_for,
    live_environ,
)
from tests.live.harness.conftest import (
    driver as driver,  # the harness suite's driver fixture, re-exported for the early-stop scenarios
)
from tests.live.harness.conftest import (
    kind as kind,  # its `LIVE_KIND` reader, which `driver` depends on
)
from tests.live.models import HAIKU


BEDROCK_HAIKU = f"anthropic.{HAIKU}"
"""Haiku's Bedrock model id. Bedrock names the vendor; the Anthropic endpoint does not (arch#judges)."""

NO_REASONING = {"reasoning_effort": "none"}
"""What the LiteLLM judge route sends: on Chat Completions a reasoning GPT such as ``gpt-6-luna``
refuses function tools unless its reasoning is off, and the verdict is a function tool."""

BEDROCK = ("AWS_BEARER_TOKEN_BEDROCK", "AWS_REGION")
DIRECT = ("ANTHROPIC_API_KEY",)
PLACEHOLDER_KEY_PREFIX = "sk-ant-test-"


@dataclass(frozen=True)
class JudgeRoute:
    """One route a judge can ride, with the model it should ask for on it."""

    name: str
    route: ApiRoute
    model: str


def judge_route_named(name: str) -> JudgeRoute:
    """The route ``name`` names, or a skip that says which credential is missing."""
    if name == "litellm":
        if not credential_present((CODEX,)) or not os.environ.get(CODEX_ENDPOINT) or not os.environ.get("CODEX_MODEL"):
            skip_unmet("the LiteLLM judge route needs CODEX_API_KEY, CODEX_BASE_URL and CODEX_MODEL")
        model = os.environ["CODEX_MODEL"]
        route = LiteLLMRoute(
            model=model, params=dict(NO_REASONING), env_params={"api_base": CODEX_ENDPOINT, "api_key": CODEX[0]}
        )
        return JudgeRoute(name, route, model)
    if name == "direct":
        present = credential_present((DIRECT,))
        if not present or os.environ.get(DIRECT[0], "").startswith(PLACEHOLDER_KEY_PREFIX):
            skip_unmet("the direct judge route needs ANTHROPIC_API_KEY (not a placeholder)")
        return JudgeRoute(name, DirectRoute(), HAIKU)
    if name == "bedrock":
        if not credential_present((BEDROCK,)):
            skip_unmet("the Bedrock judge route needs AWS_BEARER_TOKEN_BEDROCK and AWS_REGION")
        region = os.environ["AWS_REGION"]
        return JudgeRoute(name, BedrockRoute(region=region), BEDROCK_HAIKU)
    raise ValueError(name)


@pytest.fixture(params=["litellm", "direct", "bedrock"])
def judge_route(request: pytest.FixtureRequest) -> JudgeRoute:
    return judge_route_named(str(request.param))


@dataclass
class Graded:
    """A workspace with files written by hand: the judge is the subject, not an agent."""

    env: LocalEnvironment
    workspace: EnvWorkspace
    root: Path


@pytest.fixture
async def graded(tmp_path: Path) -> AsyncIterator[Graded]:
    """A local environment carrying the Claude credential, so an agent judge can run in a copy of it."""
    claude = LIVE_KINDS["claude-code"]
    environment = LocalEnvironment(
        EnvSpec(
            workspace=tmp_path / "ws",
            preservation=PreservationMode.NONE,
            sandbox=SandboxConfig(),
            task_id="judge-live",
            capture_ignore=frozenset(),
            environ=live_environ(tmp_path / "home", claude, host_user=host_home_for(tmp_path, claude) == Path.home()),
        )
    )
    await environment.start()
    try:
        build = WorkspaceBuild(
            root=environment.workspace_root, scratch=environment.scratch_root, ignore=effective_ignore_patterns()
        )
        yield Graded(environment, EnvWorkspace(environment, build), Path(str(environment.workspace_root)))
    finally:
        await environment.stop()
