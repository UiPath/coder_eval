"""The `task.html` sections that the 0.12.7 page does not have, and the edge cases of the plan:
no grade, the grader and integrity, the simulation lines, the docker environment, unmeasured counts."""

from __future__ import annotations

from typing import get_args

import pytest

from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import Cost, Usage
from coder_eval.schema.records.execution import DialogInfo, DialogStopReason, EnvironmentInfo
from coder_eval.schema.records.extension import ModelSpend, TurnEntry
from coder_eval.schema.records.grade import Grader, Integrity
from tests import factories
from tests.contract.schema.test_views import _with_thread
from tests.unit.reports.test_task_html import Page, execution, page, passed


def test_an_ungraded_replicate_has_no_criteria_section() -> None:
    rendered = page()
    assert rendered.heading("Success Criteria") is None
    assert "No criteria were evaluated" not in rendered.text


def test_a_grade_with_no_criteria_shows_the_no_criteria_card() -> None:
    assert "No criteria were evaluated" in page(grades=[passed()]).text


def test_the_grader_and_the_integrity_check_are_shown() -> None:
    grade = passed(
        grader=Grader(where="environment", trigger="evaluate", workspace="snapshot", image_digest="sha256:abc"),
        integrity=Integrity(toolset="grader_layer", changed_outside_workspace=["/etc/hosts"]),
    )
    stats = page(grades=[grade]).stats("Grader")
    assert stats == {
        "Where": "environment",
        "Trigger": "evaluate",
        "Workspace": "snapshot",
        "Image": "sha256:abc",
        "Toolset": "grader_layer",
        "Changed outside the workspace": "/etc/hosts",
    }


def test_without_an_integrity_check_the_integrity_lines_are_absent() -> None:
    stats = page(grades=[passed()]).stats("Grader")
    assert "Toolset" not in stats
    assert "Changed outside the workspace" not in stats


def test_the_simulation_shows_the_trial_the_simulator_tokens_and_cost() -> None:
    dialog = DialogInfo(
        n_trials=3,
        trial_index=1,
        total_turns=4,
        stop_reason="max_turns",
        simulator_model="claude-haiku-4-5",
        simulator_usage=Usage(uncached_input=1200, output=30),
        cost=Cost(usd=0.0123, source="rate_card"),
    )
    stats = page(execution=factories.execution(dialog=dialog)).stats("Simulation")
    assert stats["Stop reason"] == "turn cap reached (max_turns)"
    assert stats["Trial"] == "2 of 3"
    assert stats["Simulator tokens"] == "in 1,200 · out 30"
    assert "Simulator cache tokens" not in stats
    assert stats["Simulator cost"] == "$0.0123"


@pytest.mark.parametrize(
    ("written", "read", "shown"),
    [
        (1500, 9000, "write 1,500 · read 9,000"),
        (1500, 0, "write 1,500 · read 0"),
        (0, 9000, "write 0 · read 9,000"),
    ],
)
def test_the_cached_simulator_tokens_have_their_own_line(written: int, read: int, shown: str) -> None:
    usage = Usage(uncached_input=12, output=30, cache_creation=written, cache_read=read)
    dialog = DialogInfo(n_trials=1, trial_index=0, total_turns=4, stop_reason="max_turns", simulator_usage=usage)
    stats = page(execution=factories.execution(dialog=dialog)).stats("Simulation")
    assert stats["Simulator tokens"] == "in 12 · out 30"
    assert stats["Simulator cache tokens"] == shown


def test_a_crashed_dialog_is_labelled_agent_crashed() -> None:
    dialog = DialogInfo(n_trials=1, trial_index=0, total_turns=1, stop_reason="agent_crashed")
    stats = page(execution=factories.execution(dialog=dialog)).stats("Simulation")
    assert stats["Stop reason"] == "agent crashed (agent_crashed)"


@pytest.mark.parametrize("reason", get_args(DialogStopReason))
def test_every_dialog_stop_reason_has_a_label(reason: DialogStopReason) -> None:
    dialog = DialogInfo(n_trials=1, trial_index=0, total_turns=1, stop_reason=reason)
    stats = page(execution=factories.execution(dialog=dialog)).stats("Simulation")
    assert stats["Stop reason"] != f"{reason} ({reason})", "the raw reason is shown with no label"


def test_the_docker_environment_names_its_image_digest_and_user() -> None:
    environment = EnvironmentInfo(
        kind="docker", isolation="container", image="byod:0.1", image_digest="sha256:feed", user="1000"
    )
    stats = page(execution=factories.execution(environment=environment)).stats("Environment")
    assert {key: stats[key] for key in ("kind", "isolation", "image", "image_digest", "user")} == {
        "kind": "docker",
        "isolation": "container",
        "image": "byod:0.1",
        "image_digest": "sha256:feed",
        "user": "1000",
    }


def test_an_unreported_token_count_is_a_dash_not_zero() -> None:
    entry = factories.turn_entry(1)
    trajectory = factories.trajectory([factories.user_step(1, 1)], turns=[entry])
    assert entry.usage.uncached_input is None
    rendered = page(trajectory=trajectory)
    assert "in — · out — · cache —" in rendered.text


def test_an_unreported_command_count_is_a_dash() -> None:
    assert page().stat("", "Commands") == "—"


def test_a_reported_key_cannot_overwrite_a_recorded_environment_field() -> None:
    environment = EnvironmentInfo(
        kind="docker", isolation="container", image="real:1", reported={"kind": "local", "x": 1}
    )
    stats = page(execution=factories.execution(environment=environment)).stats("Environment")
    assert (stats["kind"], stats["image"], stats["x"]) == ("docker", "real:1", "1")


def test_command_telemetry_counts_every_thread_as_the_run_page_does() -> None:
    steps = [factories.user_step(1, 1), factories.tool_step(2, 1, call_id="main")]
    steps.append(factories.tool_step(3, 1, call_id="sub"))
    steps[2] = steps[2].model_copy(update={"extra": _with_thread(steps[2], "sub-1")})
    rendered = page(trajectory=factories.trajectory(steps))
    assert rendered.stat("Command Telemetry", "Total") == "2"


def test_unreported_assistant_turns_are_a_dash() -> None:
    unreported = factories.turn_entry(1, assistant_turns=None)
    digestless = factories.trajectory([factories.user_step(1, 1)], turns=[unreported])
    rendered = page(trajectory=digestless)
    assert rendered.stat("", "Turns (SDK)") == "—"
    assert rendered.stat("Generation Metrics", "Assistant Turns") == "—"


_USAGE = Usage(uncached_input=10, output=5)


def _spend(usd: float | None) -> ModelSpend:
    return ModelSpend(usage=_USAGE, cost=Cost(usd=usd, source="rate_card") if usd is not None else None)


def _two_model_turn(turn: int = 1, *, haiku: float | None = 0.25) -> TurnEntry:
    return factories.turn_entry(
        turn,
        model="sonnet",
        usage=Usage(uncached_input=20, output=10),
        by_model={"sonnet": _spend(1.0), "haiku": _spend(haiku)},
    )


def _token_page(trajectory: Trajectory | None) -> Page:
    return page(execution=execution(usage=_USAGE, cost=Cost(usd=0.5, source="rate_card")), trajectory=trajectory)


def test_the_cost_by_model_sums_every_turn_in_key_order() -> None:
    one_model = factories.turn_entry(2, model="opus", usage=_USAGE, cost=Cost(usd=0.5, source="rate_card"))
    trajectory = factories.trajectory(turns=[_two_model_turn(), one_model])
    assert (
        _token_page(trajectory).stat("Token Usage", "Cost by model") == "sonnet $1.0000 · haiku $0.2500 · opus $0.5000"
    )


def test_a_model_with_an_unmeasured_part_cost_is_not_available() -> None:
    trajectory = factories.trajectory(turns=[_two_model_turn(1), _two_model_turn(2, haiku=None)])
    assert _token_page(trajectory).stat("Token Usage", "Cost by model") == "sonnet $2.0000 · haiku N/A"


def test_a_single_model_run_has_no_cost_by_model() -> None:
    trajectory = factories.trajectory(turns=[factories.turn_entry(1, model="sonnet", usage=_USAGE)])
    assert "Cost by model" not in _token_page(trajectory).stats("Token Usage")


def test_a_replicate_with_no_trajectory_has_no_cost_by_model() -> None:
    assert "Cost by model" not in _token_page(None).stats("Token Usage")


def test_a_turn_with_tokens_and_no_model_leaves_the_cost_by_model_out() -> None:
    nameless = factories.turn_entry(2, model=None, usage=_USAGE)
    trajectory = factories.trajectory(turns=[_two_model_turn(), nameless])
    assert "Cost by model" not in _token_page(trajectory).stats("Token Usage")


def test_a_turn_that_burned_no_tokens_adds_no_model() -> None:
    empty = factories.turn_entry(2, model="opus", usage=Usage())
    trajectory = factories.trajectory(turns=[factories.turn_entry(1, model="sonnet", usage=_USAGE), empty])
    assert "Cost by model" not in _token_page(trajectory).stats("Token Usage")
