"""The two judges against real models: the smoke tasks' rubrics, and a burn-in.

Each case writes the artifact by hand into a local workspace — the judge is the subject, no
agent turn is paid for — and asserts the shape of a verdict: ``evaluated``, a `Measured` score
at or above the criterion's threshold, and a transcript the store wrote. The rationale
text is the model's and is never compared. Haiku everywhere a Claude model is asked for; the
LiteLLM route asks for `CODEX_MODEL`, the cheapest vendor model here.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest

from coder_eval.grading.agent_judge import AgentExecutor
from coder_eval.grading.checkers import Evidence, JudgeServices
from coder_eval.grading.judge import SUBMIT_VERDICT_MCP_TOOL_NAME, LLMExecutor
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.inputs.agent_config import parse_agent_config
from coder_eval.schema.inputs.criteria import AgentJudgeCriterion, LLMJudgeCriterion
from coder_eval.schema.records.common import Measured, ReplicateKey
from coder_eval.schema.records.grade import CriterionResult, JudgeDetail
from coder_eval.schema.settings import Settings
from tests.live.gates import skip_unmet
from tests.live.grading.conftest import Graded, JudgeRoute, judge_route_named
from tests.live.harness.conftest import (
    LIVE_KINDS,
    compile_one,
    credential_present,
    host_home_for,
    host_login,
    or_login,
    wanted,
)
from tests.live.models import HAIKU


pytestmark = pytest.mark.live

CLAUDE = LIVE_KINDS["claude-code"]

BURN_IN_PROMPT = (
    "The file ``hello.txt`` exists in your working directory. "
    "If its contents start with the string 'Hello' (case-sensitive), score 1.0. "
    "Otherwise score 0.0. Cite the file path and what you observed."
)

REFERENCE_PROMPT = (
    "The reference solution holds a file ``expected.txt`` that names a token. Read it from the "
    "reference path that this message names. Score 1.0 only when ``hello.txt`` in your working "
    "directory holds that token; otherwise score 0.0."
)

HOOK_SCRIPT = """\
import json, sys
with open(sys.argv[1], "a", encoding="utf-8") as seen:
    seen.write(json.load(sys.stdin)["tool_name"] + "\\n")
"""
"""A `PreToolUse` hook that permits each call and writes the tool's name to its first argument."""


def criterion_of(task: str, kind: str, type_name: str) -> LLMJudgeCriterion | AgentJudgeCriterion:
    """The judge criterion the corpus task declares, as `plan` resolved it."""
    _plan, entry = compile_one(task, {}, kind=kind)
    assert entry.task is not None
    found = [c for c in entry.task.success_criteria if c.type == type_name]
    assert len(found) == 1, f"{task} must declare exactly one {type_name}"
    criterion = found[0]
    assert isinstance(criterion, LLMJudgeCriterion | AgentJudgeCriterion)
    return criterion


def services(
    graded: Graded, route: JudgeRoute | None, store: RunStore, key: ReplicateKey, *, host_home: Path | None = None
) -> JudgeServices:
    return JudgeServices(
        route=route.route if route is not None else None,
        settings=Settings(),
        env=graded.env,
        judge_image=graded.env.image_digest,
        host_home=host_home,
        transcript_sink=store.transcript_sink(key, 1),
    )


def assert_a_verdict(result: CriterionResult, threshold: float, store: RunStore, key: ReplicateKey) -> None:
    """What every live case asserts: the verdict's shape, never its words."""
    assert result.status == "evaluated", (result.status, result.error, result.details)
    assert result.error is None, f"{result.error}\n{result.details}"
    assert isinstance(result.score, Measured), result.score
    assert result.score.value >= threshold, (result.score, result.details)
    assert isinstance(result.detail, JudgeDetail)
    assert result.detail.transcript_file is not None
    assert (store.replicate_dir(key) / result.detail.transcript_file).is_file()


def claude_login_or_skip() -> None:
    if not credential_present(CLAUDE.credentials) and not host_login(CLAUDE):
        skip_unmet(f"the agent judge needs {wanted(CLAUDE)}{or_login(CLAUDE)}")


class TestSmokeLLMJudge:
    async def test_the_poem_is_graded_on_every_reachable_route(
        self, graded: Graded, judge_route: JudgeRoute, tmp_path: Path
    ) -> None:
        plan, entry = compile_one("smoke_llm_judge.yaml", {}, kind="claude-code")
        criterion = criterion_of("smoke_llm_judge.yaml", "claude-code", "llm_judge")
        assert isinstance(criterion, LLMJudgeCriterion)
        (graded.root / "poem.txt").write_text(
            "Python winds through every line,\nA serpent's grace in code divine", "utf-8"
        )
        store = RunStore(tmp_path / "run", redactor=Redactor())
        store.write_plan(plan)
        asked = criterion.model_copy(update={"model": judge_route.model})
        ev = Evidence(
            workspace=graded.workspace, judge=services(graded, judge_route, store, entry.key), criterion_index=1
        )
        result = await LLMExecutor().check(asked, ev)
        assert_a_verdict(result, criterion.pass_threshold, store, entry.key)


class TestSmokeAgentJudge:
    async def test_greet_is_graded_by_a_haiku_judge_on_the_host(self, graded: Graded, tmp_path: Path) -> None:
        claude_login_or_skip()
        plan, entry = compile_one("smoke_agent_judge.yaml", {}, kind="claude-code")
        criterion = criterion_of("smoke_agent_judge.yaml", "claude-code", "agent_judge")
        assert isinstance(criterion, AgentJudgeCriterion)
        (graded.root / "greet.py").write_text('def greet(name: str) -> str:\n    return f"Hello, {name}!"\n', "utf-8")
        store = RunStore(tmp_path / "run", redactor=Redactor())
        store.write_plan(plan)
        agent = criterion.agent.model_copy(update={"model": HAIKU})
        asked = criterion.model_copy(update={"agent": agent})
        judge = services(graded, None, store, entry.key, host_home=host_home_for(tmp_path, CLAUDE))
        ev = Evidence(workspace=graded.workspace, judge=judge, criterion_index=1)
        result = await AgentExecutor().check(asked, ev)
        assert_a_verdict(result, criterion.pass_threshold, store, entry.key)


class TestTheBurnIn:
    """One forced verdict per transport over `hello.txt`."""

    @staticmethod
    def _hello(graded: Graded) -> None:
        (graded.root / "hello.txt").write_text("Hello, world!\n", "utf-8")

    @staticmethod
    def _store(tmp_path: Path) -> tuple[RunStore, ReplicateKey]:
        plan, entry = compile_one("smoke_llm_judge.yaml", {}, kind="claude-code")
        store = RunStore(tmp_path / "run", redactor=Redactor())
        store.write_plan(plan)
        return store, entry.key

    @pytest.mark.parametrize("name", ["direct", "bedrock"])
    async def test_llm_judge_on_the_messages_api(self, graded: Graded, tmp_path: Path, name: str) -> None:
        route = judge_route_named(name)
        self._hello(graded)
        store, key = self._store(tmp_path)
        criterion = LLMJudgeCriterion(
            description=f"burn-in / {name}",
            prompt=BURN_IN_PROMPT,
            files=["hello.txt"],
            model=route.model,
            temperature=0.0,
            max_tokens=400,
        )
        ev = Evidence(workspace=graded.workspace, judge=services(graded, route, store, key), criterion_index=1)
        result = await LLMExecutor().check(criterion, ev)
        assert_a_verdict(result, 0.7, store, key)

    async def test_agent_judge_on_the_sdk_tool_channel(self, graded: Graded, tmp_path: Path) -> None:
        claude_login_or_skip()
        self._hello(graded)
        store, key = self._store(tmp_path)
        criterion = AgentJudgeCriterion(
            description="burn-in / SDK",
            prompt=BURN_IN_PROMPT,
            max_turns=6,
            turn_timeout=120,
            agent=parse_agent_config(type="claude-code", model=HAIKU, allowed_tools=["Read", "Bash"]),
        )
        judge = services(graded, None, store, key, host_home=host_home_for(tmp_path, CLAUDE))
        ev = Evidence(workspace=graded.workspace, judge=judge, criterion_index=1)
        result = await AgentExecutor().check(criterion, ev)
        assert_a_verdict(result, 0.7, store, key)

    async def test_agent_judge_reads_the_staged_reference(self, graded: Graded, tmp_path: Path) -> None:
        """The token is only in the reference, so a right verdict needs the read; the transcript proves it."""
        claude_login_or_skip()
        token = uuid.uuid4().hex
        (graded.root / "hello.txt").write_text(token + "\n", "utf-8")
        reference = tmp_path / "reference"
        reference.mkdir()
        (reference / "expected.txt").write_text("the workspace must hold: " + token + "\n", "utf-8")
        store, key = self._store(tmp_path)
        criterion = AgentJudgeCriterion(
            description="burn-in / staged reference",
            prompt=REFERENCE_PROMPT,
            include_reference=True,
            max_turns=8,
            turn_timeout=120,
            agent=parse_agent_config(type="claude-code", model=HAIKU, allowed_tools=["Read", "Glob", "Bash"]),
        )
        judge = services(graded, None, store, key, host_home=host_home_for(tmp_path, CLAUDE))
        ev = Evidence(workspace=graded.workspace, judge=judge, criterion_index=1, reference_dir=reference)
        result = await AgentExecutor().check(criterion, ev)
        assert_a_verdict(result, 0.7, store, key)
        assert isinstance(result.detail, JudgeDetail)
        assert result.detail.transcript_file is not None
        transcript = store.read_judge_transcript(key, result.detail.transcript_file)
        assert transcript is not None
        assert any(
            call.status == "success"
            and ("references/expected.txt" in call.detail or "references/expected.txt" in call.result_preview)
            for call in transcript.tool_calls
        ), [(call.tool_name, call.detail, call.status) for call in transcript.tool_calls]

    async def test_a_hook_runs_a_script_of_the_staged_reference(self, graded: Graded, tmp_path: Path) -> None:
        """`$REFERENCE_DIR` reaches the hook: without it the script is not found, and `exit 2` blocks the verdict."""
        claude_login_or_skip()
        self._hello(graded)
        reference = tmp_path / "reference"
        reference.mkdir()
        (reference / "guard.py").write_text(HOOK_SCRIPT, "utf-8")
        seen = tmp_path / "seen.txt"
        command = f'"{Path(sys.executable).as_posix()}" "$REFERENCE_DIR/guard.py" "{seen.as_posix()}" || exit 2'
        hook = {"matcher": "*", "hooks": [{"type": "command", "command": command}]}
        store, key = self._store(tmp_path)
        criterion = AgentJudgeCriterion(
            description="burn-in / hook",
            prompt=BURN_IN_PROMPT,
            include_reference=True,
            max_turns=6,
            turn_timeout=120,
            agent=parse_agent_config(
                type="claude-code",
                model=HAIKU,
                allowed_tools=["Read"],
                claude_settings={"hooks": {"PreToolUse": [hook]}},
            ),
        )
        judge = services(graded, None, store, key, host_home=host_home_for(tmp_path, CLAUDE))
        ev = Evidence(workspace=graded.workspace, judge=judge, criterion_index=1, reference_dir=reference)
        result = await AgentExecutor().check(criterion, ev)
        assert_a_verdict(result, 0.7, store, key)
        assert SUBMIT_VERDICT_MCP_TOOL_NAME in seen.read_text("utf-8").split()
