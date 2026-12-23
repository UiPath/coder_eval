"""Grok Build against a real model, on every driver, one scenario per behaviour that must hold.

The cases that run on every driver call the shared bodies of `tests.live.harness.cli_live`: grok
asserts the same things as Pi and OpenCode and differs only in the task, the greeting and the
buckets the CLI reports. What is grok's alone is here: the models `tests.live.models.GROK` and
`GROK_ON_BEDROCK`, the smoke turn on the three endpoints its launch can reach (the Azure AI Foundry
deployment that ``GROK_BASE_URL`` names, the Bedrock route, and the LiteLLM proxy, which a fixture
starts), and the plan-mode case on the Bedrock route, where Azure's content filter cannot block it.

A model that declined to attempt a restricted tool records an `xfail` and never a skip, so a run
that could not reach the CLI's refusal still says so in its own summary line.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from dotenv import dotenv_values

from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.inputs.routing import BedrockRoute, DirectRoute, LiteLLMRoute, to_bedrock_inference_profile
from coder_eval.schema.records.common import Outcome
from coder_eval.schema.records.views import turn_entries
from coder_eval.testing import assert_buckets
from tests.live.boundary import cli_run
from tests.live.gates import skip_unmet
from tests.live.harness import cli_live
from tests.live.harness.cli_live import ALL_BUCKETS, CliSuite
from tests.live.harness.conftest import (
    BEDROCK,
    GATEWAY_VARIABLES,
    LIVE_KINDS,
    REPO,
    credential_present,
    live_session,
    on_bedrock,
    wanted,
)
from tests.live.models import GATEWAY, GROK, GROK_ON_BEDROCK, HAIKU


pytestmark = pytest.mark.live

LIVE_KIND = "grok-build"
"""Which harness the conftest builds for this module, and whose credentials it gates on."""

SUITE = CliSuite(
    kind=LIVE_KIND,
    smoke_task="grok_build_smoke_test.yaml",
    greeting="Hello, Grok!",
    reported=ALL_BUCKETS,
    cap_overshoot=None,
)
"""grok writes all five buckets on every ``usage`` line; a bucket it omits is unmeasured."""

FILTERED_400 = "API error (status 400 Bad Request): Request failed (HTTP 400)."
"""The message of grok's error line when Azure's content filter blocks the answer.

Azure's filtered answer is an HTTP 400 whose body is one stream chunk with ``finish_reason:
content_filter`` and no top-level JSON error object, so grok's error line (``Internal error:
{"message": …, "http_status": 400}``) holds only this message. A 400 with a top-level JSON error
object gives its own message (xAI's bad key: ``Incorrect API key provided``)."""

BEDROCK_CHECK_MODEL = HAIKU
"""What the Bedrock cases put in ``BEDROCK_MODEL`` when it is unset: the route check needs a value,
and grok does not read it. A Claude model, as the guide says: the judge route reads it."""

BEDROCK_REGION = "us-east-1"
"""The region of the Bedrock cases: the region where `GROK_ON_BEDROCK` was measured. The cases set
it, so a shell or a ``.env`` that names another region does not change the endpoint."""


def use_bedrock(monkeypatch: pytest.MonkeyPatch) -> str | None:
    """Point the next session at the Bedrock route, and return the model id the record must apply.

    The case skips when the Bedrock token is not reachable.
    """
    if not credential_present((BEDROCK[:1],)):
        skip_unmet(f"the Bedrock endpoint needs {BEDROCK[0]} in the environment or in .env")
    monkeypatch.setenv("API_BACKEND", "bedrock")
    monkeypatch.setenv(BEDROCK[1], BEDROCK_REGION)
    if not os.environ.get("BEDROCK_MODEL"):
        monkeypatch.setenv("BEDROCK_MODEL", BEDROCK_CHECK_MODEL)
    return to_bedrock_inference_profile(f"xai.{GROK_ON_BEDROCK}", BEDROCK_REGION)


class TestSmoke:
    async def test_the_turn_completes_and_leaves_the_file_it_was_asked_for(self, driver: str, tmp_path: Path) -> None:
        await cli_live.smoke(SUITE, driver=driver, tmp_path=tmp_path)


class TestSkills:
    async def test_the_staged_skill_is_engaged(self, driver: str, tmp_path: Path) -> None:
        await cli_live.skills(SUITE.kind, driver=driver, tmp_path=tmp_path)


class TestTheDeadline:
    async def test_a_turn_past_its_deadline_is_a_timeout_and_leaves_no_process(
        self, driver: str, tmp_path: Path
    ) -> None:
        await cli_live.deadline(SUITE, driver=driver, tmp_path=tmp_path)


class TestTheCooperativeStop:
    async def test_the_tool_call_cap_stops_the_turn_within_one_generation(self, driver: str, tmp_path: Path) -> None:
        await cli_live.tool_call_cap(SUITE, driver=driver, tmp_path=tmp_path)


class TestRestrictedTools:
    async def test_an_allowlist_of_read_leaves_no_way_to_write(self, driver: str, tmp_path: Path) -> None:
        await cli_live.restricted_tools(SUITE, driver=driver, tmp_path=tmp_path)


class TestPlanMode:
    async def test_plan_mode_writes_nothing(self, driver: str, tmp_path: Path) -> None:
        """On the direct route Azure's content filter can block the restricted prompt under grok's
        plan-mode instructions (label ``Jailbreak``), and grok reports only `FILTERED_400`. That
        crash is an `xfail`: the file check and the write check have run by then, and
        `TestPlanModeOnBedrock` runs the case in full on every live run that has the Bedrock token.
        A 400 that gives the endpoint's own message still fails.
        """
        try:
            await cli_live.plan_mode(SUITE, driver=driver, tmp_path=tmp_path)
        except AssertionError as failed:
            if on_bedrock(LIVE_KINDS[LIVE_KIND]) or FILTERED_400 not in str(failed):
                raise
            pytest.xfail(f"the endpoint's content filter blocked the plan-mode turn: {FILTERED_400}")


class TestPlanModeOnBedrock:
    async def test_plan_mode_writes_nothing_on_the_bedrock_route(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The plan-mode case with no `xfail` for a filtered 400, on the local driver: the
        workspace stays without the file, and no write succeeds."""
        use_bedrock(monkeypatch)
        await cli_live.plan_mode(SUITE, driver="local", tmp_path=tmp_path)


class TestResumeIntoANewProcess:
    async def test_a_second_process_recalls_the_first_turns_code_word(self, driver: str, tmp_path: Path) -> None:
        await cli_live.resume(SUITE, driver=driver, tmp_path=tmp_path)


class TestEndpoints:
    """The smoke turn on each tested endpoint, on the local driver: the docker driver runs the
    cases above on the Azure endpoint.

    ``API_BACKEND`` is set for each case, so a shell that exports ``API_BACKEND=bedrock`` does not
    turn the Azure case into a second Bedrock run.
    """

    @pytest.mark.parametrize("endpoint", ["azure", "bedrock"])
    async def test_the_smoke_turn_completes_on_each_endpoint(
        self, endpoint: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live = LIVE_KINDS[LIVE_KIND]
        if endpoint == "bedrock":
            expected = use_bedrock(monkeypatch)
        else:
            if not credential_present(live.credentials):
                skip_unmet(f"the Azure endpoint needs {wanted(live)} in the environment or in .env")
            monkeypatch.setenv("API_BACKEND", "direct")
            expected = GROK

        async with live_session(SUITE.smoke_task, kind=LIVE_KIND, driver="local", tmp_path=tmp_path) as session:
            attempted = await session.turn()
            written = await session.env.read(f"{session.build.root}/app.py")
            await session.env.sweep()

        assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
        assert SUITE.greeting.encode() in written, written[:200]
        route = session.entry.routes.agent
        assert isinstance(route, BedrockRoute if endpoint == "bedrock" else DirectRoute | None), route
        assert session.totals.applied.model == expected
        assert_buckets(session.trajectory, SUITE.reported)
        [turn] = session.totals.turns
        assert turn.cost is not None
        assert turn.cost.source == "rate_card", turn.cost
        assert turn.cost.usd is not None
        assert turn.cost.usd > 0


class TestTheGateway:
    def test_a_gateway_turn_is_billed_at_the_proxys_cost(
        self, gateway: tuple[str, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A `coder-eval run` on the LiteLLM route: grok sends the cost header, so the turn's cost is
        the proxy's bill, and the proxy's records of the run add up to the turn's tokens, one record
        for each generation that the decoder read.

        `cost_logger.py` writes ``input`` as the whole prompt, the cache buckets included.
        """
        base_url, master_key, cost_log = gateway
        if found := sorted(set(GATEWAY_VARIABLES) & set(dotenv_values(REPO / ".env"))):
            skip_unmet(f"the gateway case sets {', '.join(found)} itself, and .env sets them too")
        for name, value in (
            ("API_BACKEND", "litellm"),
            ("LITELLM_BASE_URL", base_url),
            ("LITELLM_AUTH_TOKEN", master_key),
            ("LITELLM_MODEL", GATEWAY),
            ("LITELLM_COST_LOG", str(cost_log)),
        ):
            monkeypatch.setenv(name, value)
        run_dir = tmp_path / "run"
        task = REPO / "tasks" / SUITE.smoke_task
        arguments = ["uv", "run", "coder-eval", "run", str(task), "--type", LIVE_KIND, "--model", GATEWAY]
        cli_run.run([*arguments, "--backend", "litellm", "--driver", "tempdir", "--run-dir", str(run_dir)])

        [replicate] = cli_run.replicates(run_dir).values()
        assert isinstance(replicate.task_plan.routes.agent, LiteLLMRoute), replicate.task_plan.routes
        execution = replicate.executed()
        assert execution.outcome is Outcome.COMPLETED, execution.error
        assert execution.harness.requested.model == GATEWAY
        assert replicate.trajectory is not None
        [turn] = turn_entries(replicate.trajectory)
        assert turn.cost is not None
        assert turn.cost.source == "proxy_actual", turn.cost
        assert turn.cost.usd is not None
        assert turn.cost.usd > 0
        run_id = RunStore(run_dir, redactor=Redactor()).read_plan().run_id
        lines = cost_log.read_text(encoding="utf-8").splitlines() if cost_log.exists() else []
        records = [record for line in lines if (record := json.loads(line))["run_id"] == run_id]
        generations = [step for step in replicate.trajectory.steps if step.source == "agent" and step.metrics]
        assert len(records) == len(generations), records
        cache_read = sum(r.get("cache_read") or 0 for r in records)
        cache_write = sum(r.get("cache_write") or 0 for r in records)
        assert sum(r["input"] for r in records) - cache_read - cache_write == turn.usage.uncached_input
        assert cache_read == turn.usage.cache_read
        assert cache_write == turn.usage.cache_creation
        assert sum(r["output"] for r in records) == turn.usage.output
