"""The Freehand harness runs against a fake ``freehand`` whose own audit is the proof.

A probe launches `FreehandHarness` through `coder_eval.testing.conformance` against a generated
``freehand`` and then reads what that child recorded: its argv, its environment, the prompt it read
on stdin, the ``config.json`` it read out of its own ``FREEHAND_HOME``, the skill copies it found
there, and the session journal it wrote there, which the runner follows. Asserting the built
launch instead would prove only that the adapter believes its own bookkeeping. `KIT` hands the
probes and the turns to the scenarios every harness suite shares, whose first is the totality gate:
one probe per enforced row and one for the cooperative stop, no more.

The `Environment` comes from the kit and never from a driver this file builds: a plugin's suite
imports `coder_eval.spi` and `coder_eval.testing` only (arch#opencode-and-pi).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from freehand_conformance_body import (
    FREEHAND_BODY,
    FREEHAND_JOURNAL_BODY,
    FREEHAND_TOOL_THEN_WAIT_BODY,
    SESSION,
    SKILL_COPIES,
)

from coder_eval.spi import Outcome, RunLimits
from coder_eval.testing import agent_extension, assert_followed
from coder_eval.testing.conformance import (
    PROMPT,
    STOP_EVENTS,
    STOP_ROW,
    Audit,
    BelowRange,
    Conformance,
    ConformanceKit,
    ReplayCase,
    RunnerBudgets,
    assert_the_turn_stopped,
    conformance_environment,
    conformance_scenarios,
    conformance_spec,
    require_audit,
    run_conformance,
    write_fake_cli,
)
from coder_eval_freehand.config import FreehandAgentConfig
from coder_eval_freehand.contract import (
    CONFIG_JSON,
    CONTRACT,
    EXECUTABLE,
    HOME_SUBPATH,
    JOURNAL_STREAM,
    MINIMUM_CLI_VERSION,
)
from coder_eval_freehand.harness import FreehandHarness


pytestmark = pytest.mark.skipif(
    os.name == "nt",
    reason="freehand refuses native Windows; the probe gives no version there (ADR 0025#freehand-docker-recommended)",
)

FAKE_VERSION = f"freehand {MINIMUM_CLI_VERSION}"
"""What freehand 0.1.5 prints for ``--version``."""

BUDGETS = RunnerBudgets(interrupt_seconds=0.5, reap_seconds=0.5)
"""A conformance kill is measured in the test's own time, not in the production five seconds."""

CAP = RunLimits(max_tool_calls=1)


CHILD_ARGV = ("-p", "-", "--json", "--provider=anthropic")
"""The arguments the fake ``freehand`` receives before the model and the key variable."""


def _home(tmp_path: Path) -> str:
    return str(tmp_path / "home")


async def _run(
    tmp_path: Path,
    *,
    body: str = FREEHAND_BODY,
    version: str = FAKE_VERSION,
    skill_roots: tuple[str, ...] = (),
    limits: RunLimits | None = None,
    **fields: Any,
) -> Conformance:
    """One turn of the Freehand harness against a fake ``freehand`` first on its PATH.

    The skills wrapper's ``exec freehand`` resolves the fake through that PATH too.
    """
    fake_dir = tmp_path / "fake-bin"
    write_fake_cli(fake_dir, EXECUTABLE, body=body, version=version)
    async with conformance_environment(tmp_path, task_id="plugin/freehand") as environment:
        spec = conformance_spec(
            FreehandAgentConfig(type="freehand", **fields),
            workspace_cwd=str(environment.workspace_root),
            home=_home(tmp_path),
            skill_roots=skill_roots,
        )
        return await run_conformance(
            FreehandHarness(), spec, env=environment, fake_dir=fake_dir, budgets=BUDGETS, limits=limits
        )


def _home_file(audit: Audit, name: str) -> str:
    """The text of ``name`` that the child read out of the ``FREEHAND_HOME`` its environment named."""
    home = Path(audit.env["FREEHAND_HOME"])
    [text] = [text for path, text in audit.config_files.items() if Path(path) == home / name]
    return text


def _skill_copies(audit: Audit) -> dict[str, str] | None:
    """``{name: SKILL.md text}`` of ``$FREEHAND_HOME/skills`` as the child found it; ``None`` when it was absent."""
    [text] = [text for path, text in audit.config_files.items() if Path(path).name == SKILL_COPIES]
    return json.loads(text)


def _skill_root(root: Path, *names: str, without_skill: tuple[str, ...] = ()) -> str:
    """A skill root with a ``SKILL.md`` in each of ``names`` that names the root, and a folder with none for
    each of ``without_skill``."""
    root.mkdir(parents=True)
    for name in (*names, *without_skill):
        (root / name).mkdir()
    for name in names:
        (root / name / "SKILL.md").write_text(_skill_text(name, root), encoding="utf-8")
    return str(root)


def _skill_text(name: str, root: Path) -> str:
    return f"# {name} in {root.name}\n"


async def _probe_plugin_skills(tmp_path: Path) -> None:
    """Each skill folder of each root is copied under its name; the later root wins, and a folder with no
    ``SKILL.md`` or an empty root copies nothing. The wrapper hands freehand its argv and the prompt on stdin."""
    first = _skill_root(tmp_path / "roots" / "root a", "alpha", "beta", without_skill=("notes",))
    second = _skill_root(tmp_path / "roots" / "b", "alpha")
    empty = _skill_root(tmp_path / "roots" / "c")
    result = await _run(tmp_path, skill_roots=(first, second, empty), model="a model")
    assert result.attempt.line.outcome is Outcome.COMPLETED
    audit = require_audit(result)
    assert audit.argv == (*CHILD_ARGV, "--model=a model", "--api-key-env=ANTHROPIC_API_KEY")
    assert audit.stdin == PROMPT
    assert _skill_copies(audit) == {
        "alpha": _skill_text("alpha", Path(second)),
        "beta": _skill_text("beta", Path(first)),
    }


async def _probe_unstaged(tmp_path: Path) -> None:
    """The other half of the `plugin_skills` row: a run that staged nothing runs ``freehand`` with no wrapper,
    which is the only writer of ``$FREEHAND_HOME/skills``."""
    audit = require_audit(await _run(tmp_path))
    assert audit.argv == (*CHILD_ARGV, "--api-key-env=ANTHROPIC_API_KEY")
    assert _skill_copies(audit) is None


async def _probe_stop(tmp_path: Path) -> None:
    """The cap is enforced by the runner; the child only has to still be running to take the SIGINT."""
    result = await _run(tmp_path, body=FREEHAND_TOOL_THEN_WAIT_BODY, limits=CAP)
    assert_the_turn_stopped(result)
    assert [line.event for line in result.lines if hasattr(line, "event")] == list(STOP_EVENTS)
    assert "SIGINT" in require_audit(result).signals


KIT = ConformanceKit(
    contract=CONTRACT,
    run=_run,
    harness=FreehandHarness,
    probes={"plugin_skills": _probe_plugin_skills, STOP_ROW: _probe_stop},
    unstaged=_probe_unstaged,
    session=lambda _: SESSION,
    recorded_version=MINIMUM_CLI_VERSION,
    below_range=BelowRange(answer="freehand 0.1.4", minimum=MINIMUM_CLI_VERSION),
    replays={
        "complete": ReplayCase(outcome=Outcome.COMPLETED),
        "capped": ReplayCase(outcome=Outcome.TOOL_CALL_CAP, body=FREEHAND_TOOL_THEN_WAIT_BODY, limits=CAP),
        "journal": ReplayCase(outcome=Outcome.COMPLETED, body=FREEHAND_JOURNAL_BODY),
    },
)
SCENARIOS = conformance_scenarios(KIT)


@pytest.mark.parametrize("name", sorted(SCENARIOS))
async def test_the_shared_scenario(name: str, tmp_path: Path) -> None:
    await SCENARIOS[name](tmp_path)


class TestTheTurnTheChildScripted:
    async def test_the_prompt_reaches_stdin_and_the_config_reaches_the_home(self, tmp_path: Path) -> None:
        audit = require_audit(await _run(tmp_path))
        assert audit.stdin == PROMPT
        assert json.loads(_home_file(audit, "config.json")) == CONFIG_JSON

    async def test_the_child_runs_in_its_own_home_with_no_bearer_token(self, tmp_path: Path) -> None:
        audit = require_audit(await _run(tmp_path))
        assert audit.env["ANTHROPIC_AUTH_TOKEN"] == ""
        assert audit.env["FREEHAND_HOME"].startswith(f"{_home(tmp_path)}/{HOME_SUBPATH}/")

    async def test_the_runner_stores_the_journal_the_child_wrote_and_each_generation_books_it(
        self, tmp_path: Path
    ) -> None:
        result = await _run(tmp_path, body=FREEHAND_JOURNAL_BODY)
        assert result.attempt.line.outcome is Outcome.COMPLETED
        journal = Path(require_audit(result).env["FREEHAND_HOME"]) / "sessions" / SESSION / "log" / "journal.jsonl"
        assert_followed(result.lines, JOURNAL_STREAM, journal.read_text(encoding="utf-8").splitlines())
        steps = [agent_extension(step, main_only=True) for step in result.trajectory.steps]
        assert [(step.usage.uncached_input, step.usage.output) for step in steps if step is not None] == [(50, 10)] * 2
