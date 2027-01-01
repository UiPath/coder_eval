"""The rules every harness kind shares, as one matrix over the registered kinds (ADR 0029#kind-parity-matrix).

Five rows: ``model-named`` (a main-thread agent step of a replayed live recording names its model, or
the preflight refuses a config with no ``agent.model``), ``cost-measured`` (a replayed live recording
has a measured cost), ``first-output`` (a replayed live recording has a first-output latency on a main-
thread step if and only if the contract reports it, and never on a sub-agent step), ``failed-call`` (a
decode case ends a call ``error``) and ``refused-call`` (a decode case ends a call
``permission_denied``). A cell that a kind cannot meet is a strict xfail in ``EXEMPT``, with its reason:
a fix turns the cell red until its row leaves the table. A kind whose config is agentless has no cells.
A status row checks that a reviewed decode case exists; the kind's own decode test checks that the
decoder agrees with the case.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coder_eval.harness.base import Harness
from coder_eval.harness.registry import load_harnesses
from coder_eval.harness.replay import replay
from coder_eval.kernel.attempt_state import thread_of
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.extension import ObservationStatus, Requested
from coder_eval.schema.records.views import agent_extension, trajectory_extension
from coder_eval.schema.settings import Settings
from coder_eval.testing.goldens import DecodeCase
from tools.workspace import extension_packages


HERE = Path(__file__).parent
KINDS = {kind: cls for kind, cls in sorted(load_harnesses().items()) if not cls.config_model.agentless}

ROW_STATUS: dict[str, ObservationStatus] = {"failed-call": "error", "refused-call": "permission_denied"}

EXEMPT: dict[tuple[str, str], str] = {
    ("opencode", "model-named"): (
        "OpenCode's events name no model, and with no agent.model it runs on its own configured default, "
        "which coder-eval does not read."
    ),
    ("studio-web", "model-named"): (
        "The bridge names the model in the turn's result, after the earlier generations closed "
        "(studio-web DECISIONS.md, usage-per-turn-model-read-back)."
    ),
    ("antigravity", "refused-call"): (
        "A refused call is a TEXT_RESPONSE ERROR step with no tool call, so there is no call to end "
        "(docs/agents/ANTIGRAVITY.md)."
    ),
    ("freehand", "refused-call"): (
        "Freehand has no permission check: its one tool, bash, runs every call, so no call is refused "
        "(ADR 0025#freehand-bash-is-canonical-bash)."
    ),
    ("studio-web", "refused-call"): (
        "The bridge writes no status for a refused call (studio-web DECISIONS.md, refused-call-has-no-status)."
    ),
}


def _package_tests(cls: type[Harness]) -> Path | None:
    """The ``tests`` folder of the plugin member that holds the class."""
    tests = {package.name: package.parent / "tests" for package in extension_packages()}
    return tests.get(cls.__module__.partition(".")[0])


def _recordings(kind: str, cls: type[Harness]) -> list[Path]:
    found = sorted(HERE.glob(f"{kind}/live_*.jsonl"))
    tests = _package_tests(cls)
    if tests is not None:
        found += sorted(tests.glob("recordings/live_*.jsonl"))
    return found


def _replayed(kind: str, cls: type[Harness]) -> list[Trajectory]:
    """Each live recording of the kind, replayed with the model a type-only config launches with."""
    recordings = _recordings(kind, cls)
    assert recordings, f"{kind} has no live recording"
    config = cls.config_model.model_validate({"type": kind})
    requested = Requested(model=cls.effective_model(config, None, None))
    return [replay(path, cls(), requested=requested) for path in recordings]


def _cells(*rows: str) -> list[pytest.ParameterSet]:
    return [
        pytest.param(
            row,
            kind,
            cls,
            id=f"{row}-{kind}",
            marks=[pytest.mark.xfail(strict=True, raises=AssertionError, reason=EXEMPT[(kind, row)])]
            if (kind, row) in EXEMPT
            else [],
        )
        for row in rows
        for kind, cls in KINDS.items()
    ]


@pytest.mark.parametrize(("row", "kind", "cls"), _cells("model-named"))
def test_model_named(row: str, kind: str, cls: type[Harness]) -> None:
    del row
    config = cls.config_model.model_validate({"type": kind})
    if any(problem.path == "agent.model" for problem in cls.preflight(config, Settings(), None)):
        return
    for trajectory in _replayed(kind, cls):
        main = [step for step in trajectory.steps if step.source == "agent" and thread_of(step) is None]
        assert main, f"{kind}: a recording has no main-thread agent step"
        unnamed = [step.step_id for step in main if not step.model_name]
        assert unnamed == [], f"{kind}: main-thread agent steps with no model"


@pytest.mark.parametrize(("row", "kind", "cls"), _cells("cost-measured"))
def test_cost_measured(row: str, kind: str, cls: type[Harness]) -> None:
    del row
    for trajectory in _replayed(kind, cls):
        extension = trajectory_extension(trajectory)
        assert extension is not None
        assert extension.cost.usd is not None, f"{kind}: a recording has no measured cost"


@pytest.mark.parametrize(("row", "kind", "cls"), _cells("first-output"))
def test_first_output(row: str, kind: str, cls: type[Harness]) -> None:
    del row
    measured = [
        thread_of(step)
        for trajectory in _replayed(kind, cls)
        for step in trajectory.steps
        if (extension := agent_extension(step)) is not None and extension.first_output_latency_ms is not None
    ]
    assert (None in measured) == cls.contract.reports_first_output_latency
    assert set(measured) <= {None}, f"{kind}: a sub-agent step has a first-output latency"


@pytest.mark.parametrize(("row", "kind", "cls"), _cells("failed-call", "refused-call"))
def test_status_row(row: str, kind: str, cls: type[Harness]) -> None:
    tests = _package_tests(cls)
    assert tests is not None, f"{kind} is in no plugin member"
    raw = yaml.safe_load((tests / "decode_cases.yaml").read_text(encoding="utf-8"))
    cases = [DecodeCase.model_validate(case) for case in raw]
    status = ROW_STATUS[row]
    assert any(
        fact["fact"] == "ToolEnded" and fact.get("status") == status for case in cases for fact in case.facts or ()
    ), f"{kind}: no decode case ends a call {status}"
