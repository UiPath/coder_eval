"""Freehand against a real model, on every driver, one scenario per behaviour that must hold.

The cases that run on every driver call the shared bodies of `tests.live.harness.cli_live`.
Freehand has no permission check and no tool list, so it has no restricted-tools case and no
plan-mode case. What is Freehand's alone is here: the smoke turn on the three endpoints its launch
can reach on the local driver (Haiku on the Anthropic API and on Bedrock, `OPENAI_LUNA` on the Azure
OpenAI deployment that ``FREEHAND_OPENAI_BASE_URL`` names, not on ``api.openai.com``), the LiteLLM
proxy for each provider, which a fixture starts, and the run on Azure whose judge grades on Bedrock
(ADR 0031#evaluation-backend-set-apart).

Each main generation reads its buckets from the journal's `model_call` record, and the turn reads
them from `result.usage` (ADR 0025#freehand-usage-from-journal). The smoke case also checks that the
stored stream holds the journal's `follow` lines, on each driver (ADR 0026).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from dotenv import dotenv_values

from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.inputs.routing import BedrockRoute, DirectRoute, LiteLLMRoute, to_bedrock_inference_profile
from coder_eval.schema.records.common import BucketExpectation, Measured, Outcome
from coder_eval.schema.records.stream import HarnessLine
from coder_eval.schema.records.views import agent_steps, turn_entries
from coder_eval.testing import assert_buckets, assert_identities
from coder_eval_freehand.contract import HOME_SUBPATH, JOURNAL_STREAM
from tests.live.boundary import cli_run
from tests.live.gates import skip_unmet
from tests.live.harness import cli_live
from tests.live.harness.cli_live import PROBE_SKILL, CliSuite
from tests.live.harness.conftest import BEDROCK, GATEWAY_VARIABLES, LIVE_KINDS, REPO, credential_present, live_session
from tests.live.harness.reading import assert_the_kill_ended_the_turn, calls_of
from tests.live.models import GATEWAY, HAIKU, OPENAI_LUNA


pytestmark = pytest.mark.live

LIVE_KIND = "freehand"
"""Which harness the conftest builds for this module, and whose credentials it gates on."""

MEASURED: dict[str, BucketExpectation] = dict.fromkeys(
    ("uncached_input", "output", "cache_read", "cache_creation"), "reported"
)
"""What each main generation reads from its journal `model_call` record, on every endpoint."""

REPORTED: dict[str, BucketExpectation] = {**MEASURED, "reasoning": "absent"}
"""What each main generation of a Haiku turn reports: Freehand writes a reasoning count of 0, which is `None`."""

SUITE = CliSuite(
    kind=LIVE_KIND,
    smoke_task="freehand_smoke_test.yaml",
    greeting="Hello, Freehand!",
    reported=REPORTED,
    cap_overshoot=None,
)

MAX_TURNS_CAP = "run_limits/max_turns_cap.yaml"

BEDROCK_REGION = "us-east-1"
"""The region of the Bedrock case. The case sets it, so a shell or a ``.env`` that names another
region does not change the endpoint."""

ENDPOINT_BUCKETS: dict[str, dict[str, BucketExpectation]] = {
    "direct": REPORTED,
    "openai": MEASURED,
    "bedrock": REPORTED,
}
"""What each main generation of an endpoint case reports: `OPENAI_LUNA` can give a reasoning count,
and Haiku gives none."""

PROVIDER_OVERRIDES: dict[str, dict[str, str]] = {
    "direct": {},
    "openai": {"agent.provider": "openai", "agent.model": OPENAI_LUNA},
    "bedrock": {},
}
"""The overrides of each endpoint case: only the OpenAI case changes the provider and the model."""


def use_bedrock(monkeypatch: pytest.MonkeyPatch) -> str | None:
    """Point the next session at the Bedrock route, and return the model id the record must apply.

    The case skips when the Bedrock token is not reachable.
    """
    if not credential_present((BEDROCK[:1],)):
        skip_unmet(f"the Bedrock endpoint needs {BEDROCK[0]} in the environment or in .env")
    monkeypatch.setenv("API_BACKEND", "bedrock")
    monkeypatch.setenv(BEDROCK[1], BEDROCK_REGION)
    if not os.environ.get("BEDROCK_MODEL"):
        monkeypatch.setenv("BEDROCK_MODEL", HAIKU)
    return to_bedrock_inference_profile(HAIKU, BEDROCK_REGION)


class TestSmoke:
    async def test_the_turn_completes_and_leaves_the_file_it_was_asked_for(self, driver: str, tmp_path: Path) -> None:
        """The stored stream also holds the records of the session journal, read through the launch glob,
        and the generations add up to the turn with no residual: no record is lost or read twice."""
        session = await cli_live.smoke(SUITE, driver=driver, tmp_path=tmp_path)
        assert [turn.reconciliation for turn in session.totals.turns] == [None], session.totals.turns
        followed = [line for line in session.lines if isinstance(line, HarnessLine) and line.src == "follow"]
        assert followed, "the stored stream holds no line of the session journal"
        assert {line.stream for line in followed} == {JOURNAL_STREAM}
        kinds = [json.loads(line.line).get("kind") for line in followed]
        assert "model_call" in kinds, kinds


class TestSkills:
    async def test_the_staged_skill_is_engaged(self, driver: str, tmp_path: Path) -> None:
        """A resolved call reads the copy that the launch makes in ``FREEHAND_HOME``: on the local driver
        the model can also find the source folder in the host repository, which credits the skill too."""
        session = await cli_live.skills(SUITE.kind, driver=driver, tmp_path=tmp_path)
        calls = calls_of(session)
        copied = f"/skills/{PROBE_SKILL}/"
        read = [
            call
            for call in calls
            if call.status is not None and f"{HOME_SUBPATH}/" in (text := json.dumps(call.arguments)) and copied in text
        ]
        assert read, f"no resolved call read the copied {PROBE_SKILL}: {calls}"


class TestTheDeadline:
    async def test_a_turn_past_its_deadline_is_a_timeout_and_leaves_no_process(
        self, driver: str, tmp_path: Path
    ) -> None:
        await cli_live.deadline(SUITE, driver=driver, tmp_path=tmp_path)


class TestTheCooperativeStop:
    async def test_the_tool_call_cap_stops_the_turn_within_one_generation(self, driver: str, tmp_path: Path) -> None:
        await cli_live.tool_call_cap(SUITE, driver=driver, tmp_path=tmp_path)


class TestMaxTurns:
    async def test_max_turns_stops_the_turn(self, driver: str, tmp_path: Path) -> None:
        """``max_turns`` counts the model calls, and the monitor's stop kills the turn.

        The monitor stops the turn when model call cap + 1 starts, so that generation is open at the
        stop and closes unmeasured; a failed call that Freehand moved past is dropped. The turn holds
        the cap of generations or one more (ADR 0025#freehand-own-turn-limit-stays).
        """
        async with live_session(MAX_TURNS_CAP, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path) as session:
            attempted = await session.turn()
            events = session.events()
            swept = await session.env.sweep()

        assert attempted.line.outcome is Outcome.MODEL_TURN_CAP, attempted.line.error
        assert "interrupt_sent" in events
        assert_the_kill_ended_the_turn(session, "stop_requested")
        assert session.entry.task is not None
        assert session.entry.task.run_limits is not None
        cap = session.entry.task.run_limits.max_turns
        assert cap is not None
        generations = len(agent_steps(session.trajectory))
        assert cap <= generations <= cap + 1, f"the cap of {cap} let {generations} generations end"
        assert swept.count == 0
        assert_identities(session.trajectory)


class TestResumeIntoANewProcess:
    async def test_a_second_process_recalls_the_first_turns_code_word(self, driver: str, tmp_path: Path) -> None:
        await cli_live.resume(SUITE, driver=driver, tmp_path=tmp_path)


class TestEndpoints:
    """The smoke turn on each tested endpoint, on the local driver: the docker driver runs the
    cases above on the Anthropic API.

    ``API_BACKEND`` is set for each case, so a shell that exports ``API_BACKEND=bedrock`` does not
    turn a direct case into a second Bedrock run. The host holds both keys, so each direct case also
    shows that the launch gives the agent the key of its provider. The OpenAI case runs on the Azure
    deployment with its key in ``OPENAI_API_KEY``; the Azure key fails on ``api.openai.com``, so a
    completed turn shows that the request reached Azure.
    """

    @pytest.mark.parametrize("endpoint", ["direct", "openai", "bedrock"])
    async def test_the_smoke_turn_completes_on_each_endpoint(
        self, endpoint: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live = LIVE_KINDS[LIVE_KIND]
        if endpoint == "bedrock":
            expected = use_bedrock(monkeypatch)
        else:
            if not credential_present(live.credentials):
                skip_unmet(f"the {endpoint} endpoint needs {' and '.join(live.names)} in the environment or in .env")
            if endpoint == "openai" and not credential_present((("FREEHAND_OPENAI_BASE_URL",),)):
                skip_unmet(
                    "the openai endpoint runs on the Azure OpenAI deployment that FREEHAND_OPENAI_BASE_URL"
                    + " names; set it and put that deployment's key in OPENAI_API_KEY"
                )
            monkeypatch.setenv("API_BACKEND", "direct")
            expected = OPENAI_LUNA if endpoint == "openai" else HAIKU

        async with live_session(
            SUITE.smoke_task,
            kind=LIVE_KIND,
            driver="local",
            tmp_path=tmp_path,
            overrides=PROVIDER_OVERRIDES[endpoint],
        ) as session:
            attempted = await session.turn()
            assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
            written = await session.env.read(f"{session.build.root}/app.py")
            await session.env.sweep()

        assert SUITE.greeting.encode() in written, written[:200]
        route = session.entry.routes.agent
        assert isinstance(route, BedrockRoute if endpoint == "bedrock" else DirectRoute | None), route
        assert session.totals.applied.model == expected
        assert_buckets(session.trajectory, ENDPOINT_BUCKETS[endpoint])
        assert_identities(session.trajectory)
        [turn] = session.totals.turns
        assert turn.reconciliation is None, "the generations add up to the turn: no record is lost or read twice"
        for bucket in (turn.usage.uncached_input, turn.usage.output, turn.usage.cache_read, turn.usage.cache_creation):
            assert isinstance(bucket, int), turn.usage
        assert turn.cost is not None
        assert turn.cost.source == "rate_card", turn.cost
        assert turn.cost.usd is not None
        assert turn.cost.usd > 0


class TestTheGateway:
    @pytest.mark.parametrize("provider", ["anthropic", "openai"])
    def test_a_gateway_turn_is_billed_at_the_rate_card(
        self, provider: str, gateway: tuple[str, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A `coder-eval run` on the LiteLLM route, through ``/v1/messages`` or ``/v1/responses``.

        Freehand sends no cost header (ADR 0025#freehand-cost-tag-cannot-travel), so the turn's cost
        comes from the rate card, and no record of the proxy's cost log names this run.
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
        provider_flag = ["-D", f"agent.provider={provider}"]
        cli_run.run(
            [*arguments, *provider_flag, "--backend", "litellm", "--driver", "tempdir", "--run-dir", str(run_dir)]
        )

        [replicate] = cli_run.replicates(run_dir).values()
        assert isinstance(replicate.task_plan.routes.agent, LiteLLMRoute), replicate.task_plan.routes
        execution = replicate.executed()
        assert execution.outcome is Outcome.COMPLETED, execution.error
        assert execution.harness.requested.model == GATEWAY
        assert replicate.trajectory is not None
        [turn] = turn_entries(replicate.trajectory)
        assert turn.cost is not None
        assert turn.cost.source == "rate_card", turn.cost
        assert turn.cost.usd is not None
        assert turn.cost.usd > 0
        run_id = RunStore(run_dir, redactor=Redactor()).read_plan().run_id
        lines = cost_log.read_text(encoding="utf-8").splitlines() if cost_log.exists() else []
        assert [record for line in lines if (record := json.loads(line))["run_id"] == run_id] == []


EVALUATION_TASK = f"""task_id: evaluation_backend
description: Freehand writes a poem, and a Haiku judge on Bedrock grades it.
initial_prompt: "Create the file poem.txt that holds only a 2-line poem about Python. Then reply with the word done."
run_limits:
  max_tool_calls: 6
agent:
  type: freehand
success_criteria:
  - type: file_exists
    path: poem.txt
    description: The agent wrote the file.
  - type: llm_judge
    description: A structural check of the poem.
    files: [poem.txt]
    model: {HAIKU}
    max_tokens: 200
    pass_threshold: 0.5
    prompt: |
      You are grading a 2-line poem about Python. Score 1.0 if the file contains exactly 2 non-empty
      lines AND the word 'Python' (case-insensitive) appears at least once. Score 0.0 otherwise.
      Do not penalize style, rhyme, or meter; this is a structural check.
"""
"""The judged task of the evaluation-backend case: the judge runs Haiku, the agent ``OPENAI_LUNA``.

The prompt asks for a reply, because Freehand crashes a turn that ends in three empty replies."""


class TestTheEvaluationBackend:
    def test_freehand_runs_on_azure_and_its_judge_on_bedrock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The agent's endpoint is an Azure OpenAI host and the case reads no OpenAI key from ``.env``, so a completed
        turn shows that the Azure deployment served ``OPENAI_LUNA``; the judge's route in the plan and on the
        grade is Bedrock (``EVALUATION_BACKEND=bedrock`` beside ``--backend direct``)."""
        dotenv = dotenv_values(REPO / ".env")
        url, key = os.environ.get("FREEHAND_OPENAI_BASE_URL"), os.environ.get("OPENAI_API_KEY")
        if not (url and key) or key == dotenv.get("OPENAI_API_KEY"):
            skip_unmet(
                "the evaluation-backend case runs on the Azure OpenAI deployment: export FREEHAND_OPENAI_BASE_URL"
                + " and its key in OPENAI_API_KEY (the case does not read them from .env)"
            )
        if not (urlsplit(url).hostname or "").endswith(".openai.azure.com"):
            skip_unmet("FREEHAND_OPENAI_BASE_URL names another host than an Azure OpenAI deployment")
        defaults = {BEDROCK[1]: BEDROCK_REGION, "BEDROCK_MODEL": HAIKU}
        for name in (*BEDROCK, "BEDROCK_MODEL"):
            value = os.environ.get(name) or dotenv.get(name) or defaults.get(name)
            if not value:
                skip_unmet(f"the judge runs on Bedrock and needs {name} in the environment or in .env")
            monkeypatch.setenv(name, value)
        monkeypatch.setenv("API_BACKEND", "direct")
        monkeypatch.setenv("EVALUATION_BACKEND", "bedrock")
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        task = tmp_path / "tasks" / "evaluation_backend.yaml"
        task.parent.mkdir()
        task.write_text(EVALUATION_TASK, encoding="utf-8")
        run_dir = tmp_path / "run"

        arguments = ["uv", "run", "--project", str(REPO), "coder-eval", "run", str(task), "--type", LIVE_KIND]
        arguments += ["--model", OPENAI_LUNA, "-D", "agent.provider=openai", "--backend", "direct"]
        cli_run.run([*arguments, "--driver", "tempdir", "--run-dir", str(run_dir)], cwd=cwd)

        [replicate] = cli_run.replicates(run_dir).values()
        routes = replicate.task_plan.routes
        assert routes.agent == DirectRoute(), routes
        judge = routes.judge
        assert isinstance(judge, BedrockRoute), routes
        assert judge.model is None, judge
        execution = replicate.executed()
        assert execution.outcome is Outcome.COMPLETED, execution.error
        assert execution.harness.requested.model == OPENAI_LUNA
        assert execution.harness.applied.model == OPENAI_LUNA
        grade = replicate.last_grade
        assert grade is not None
        assert grade.grader.route == judge
        [judged] = [result for result in grade.criteria if result.type == "llm_judge"]
        assert isinstance(judged.score, Measured), judged
