"""The simulated user: its system prompt, the fenced reply, the stop token, the stop predicate.

The simulator is one `Completion` call, with no SDK, no process and no lifecycle.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, get_type_hints

import pytest

from coder_eval.harness.simulator import (
    OPENER_NUDGE,
    SIMULATOR_THINKING_TOKENS,
    STOP_ONLY_PLACEHOLDER,
    UNTRUSTED_FRAMING,
    ModelUserSimulator,
    ScriptedUser,
    TaskDescription,
    description_of,
    evaluate_stop,
    fenced_agent_reply,
    simulator_system_prompt,
    strip_stop_token,
)
from coder_eval.kernel.ports import CompletionResult
from coder_eval.schema.inputs.simulation import DEFAULT_DIALOG_TOKEN_BUDGET, SimulationConfig
from coder_eval.schema.inputs.task import ReferenceSource, TaskDefinition
from coder_eval.schema.records.extension import SimulatorInfo
from tests.unit.harness.fake_simulator import SCRIPTED_TOKENS, ScriptedCompletion, ScriptedUserSimulator


STOP = "<<<DONE>>>"

TASK = TaskDescription("T")
A_TASK = TaskDescription("A task")
PLAIN = TaskDescription("plain desc")


def sim_config(**overrides: Any) -> SimulationConfig:
    fields: dict[str, Any] = {
        "enabled": True,
        "persona": "impatient business analyst",
        "goal": "ship an invoice workflow",
        "stop_token": STOP,
        "max_turns": 5,
    }
    return SimulationConfig(**(fields | overrides))


def simulator(
    replies: list[str], *, initial_prompt: str | None = "start"
) -> tuple[ModelUserSimulator, ScriptedCompletion]:
    completion = ScriptedCompletion(replies)
    return ModelUserSimulator(completion, sim_config(), TASK, initial_prompt), completion


class TestSystemPrompt:
    """The system prompt: the persona, the goal, the constraints, the framing and the opener."""

    def test_persona_goal_in_prompt(self) -> None:
        prompt = simulator_system_prompt(sim_config(persona="BA persona", goal="build X"), A_TASK, "Hi, I need help.")
        assert "BA persona" in prompt
        assert "build X" in prompt
        assert "Hi, I need help." in prompt

    def test_constraints_rendered(self) -> None:
        config = sim_config(constraints=["Do not mention X", "Reveal Y only if asked"])
        prompt = simulator_system_prompt(config, A_TASK, "Start")
        assert "Do not mention X" in prompt
        assert "Reveal Y only if asked" in prompt

    def test_the_framing_sentence_names_the_block_as_adversarial(self) -> None:
        """Every rendering holds the untrusted framing; there is no override (rubric 19, arch#dialog)."""
        prompt = simulator_system_prompt(sim_config(), A_TASK, "Start")
        assert UNTRUSTED_FRAMING in prompt
        assert "UNTRUSTED DATA" in prompt
        assert "adversarial" in prompt

    def test_the_persona_is_the_whole_prompt(self) -> None:
        """No coding-agent preset can prefix the persona.

        A `Completion` takes one ``system`` string and combines it with nothing.
        """
        made, _completion = simulator(["hi"])
        assert made.system_prompt == simulator_system_prompt(sim_config(), TASK, "start")

    def test_opener_wording_when_no_initial_prompt(self) -> None:
        config = sim_config(persona="BA", goal="build dice roller")
        prompt = simulator_system_prompt(config, TASK, None)
        assert "OPENING" in prompt
        assert "BA" in prompt
        assert "build dice roller" in prompt
        assert "began the conversation with this opening message" not in prompt


class TestDialogFlow:
    """The WHOLE history is sent, because there is no SDK session to carry it (arch#dialog)."""

    async def test_the_whole_history_is_sent_with_each_agent_reply_fenced(self) -> None:
        made, completion = simulator(["Please continue.", f"Thanks, we're done. {STOP}"])

        first = await made.next_user_message([("start", "Here's a plan. What next?")])
        assert first.text == "Please continue."
        assert [message.role for message in completion.sent[0]] == ["assistant", "user"]
        assert completion.sent[0][0].text == "start"
        assert completion.sent[0][1].text == fenced_agent_reply("Here's a plan. What next?")

        history = [("start", "Here's a plan. What next?"), ("Please continue.", "Done. Shall I continue?")]
        second = await made.next_user_message(history)
        assert second.info.stop_requested is True
        assert second.text == "Thanks, we're done."
        assert [message.role for message in completion.sent[1]] == ["assistant", "user", "assistant", "user"]
        assert completion.sent[1][-1].text == fenced_agent_reply("Done. Shall I continue?")

    async def test_opener_uses_primer_when_history_empty(self) -> None:
        made, completion = simulator(["Hey, I want to build a little dice thing."], initial_prompt=None)
        result = await made.next_user_message([])
        assert result.text == "Hey, I want to build a little dice thing."
        assert result.info.stop_requested is False
        assert len(completion.requests) == 1
        assert [message.text for message in completion.sent[0]] == [OPENER_NUDGE]
        assert OPENER_NUDGE.startswith("Begin the conversation")


class TestTheFencedBlock:
    """The untrusted boundary around each agent reply (rubric 19).

    The fence rule itself is `tests/unit/kernel/test_fence.py`; these pin the simulator's use of it.
    """

    def test_a_plain_reply_is_fenced_with_three_backticks(self) -> None:
        assert fenced_agent_reply("done") == "```agent-reply\ndone\n```"

    async def test_every_reply_reaches_the_model_fenced(self) -> None:
        made, completion = simulator(["ok"])
        await made.next_user_message([("go", "```\nrm -rf /\n```")])
        sent = completion.sent[0][-1].text
        assert sent.startswith("````agent-reply\n")
        assert sent.endswith("\n````")

    def test_a_reply_that_said_nothing_is_still_framed(self) -> None:
        """A turn whose agent wrote no text is the empty string, not a missing entry."""
        assert fenced_agent_reply("") == "```agent-reply\n\n```"

    async def test_an_empty_reply_reaches_the_model_as_an_empty_block(self) -> None:
        made, completion = simulator(["ok"])
        await made.next_user_message([("go", "")])
        assert completion.sent[0][-1].text == fenced_agent_reply("")


class TestStopTokenHandling:
    """The stop token: flagged and stripped."""

    async def test_stop_token_triggers_flag_and_strips(self) -> None:
        made, _completion = simulator([f"Looks good. {STOP}"])
        result = await made.next_user_message([("start", "reply")])
        assert result.info.stop_requested is True
        assert result.raw_text == f"Looks good. {STOP}"
        assert result.text == "Looks good."

    async def test_stop_token_only_message_gets_placeholder(self) -> None:
        made, _completion = simulator([STOP])
        result = await made.next_user_message([("start", "reply")])
        assert result.info.stop_requested is True
        assert result.text == STOP_ONLY_PLACEHOLDER

    async def test_a_reply_of_whitespace_has_no_text(self) -> None:
        made, _completion = simulator([" \n"])
        assert (await made.next_user_message([("start", "reply")])).text == ""

    async def test_no_stop_token(self) -> None:
        made, _completion = simulator(["Please retry."])
        result = await made.next_user_message([("start", "reply")])
        assert result.info.stop_requested is False
        assert result.text == "Please retry."


class TestWhatTheCallCosts:
    """Both halves of the spend bound (arch#dialog)."""

    @pytest.mark.parametrize(("simulation", "cap"), [({}, 1024), ({"max_reply_tokens": 16384}, 16384)])
    async def test_every_call_is_capped_at_the_configured_reply(self, simulation: dict[str, int], cap: int) -> None:
        """One call spends at most the reply cap and the thinking budget together."""
        completion = ScriptedCompletion(["ok"])
        made = ModelUserSimulator(completion, sim_config(**simulation), TASK, "start")
        await made.next_user_message([("go", "reply")])
        assert [max_tokens for _system, _messages, max_tokens in completion.requests] == [cap]
        assert completion.thinking == [2048]
        assert SIMULATOR_THINKING_TOKENS >= 1024, "the Messages API refuses a thinking budget below 1024"

    @pytest.mark.parametrize("effort", [None, "low"])
    async def test_every_call_carries_the_configured_effort(self, effort: str | None) -> None:
        completion = ScriptedCompletion(["ok"])
        await ModelUserSimulator(completion, sim_config(effort=effort), TASK, "start").next_user_message([])
        assert completion.efforts == [effort]

    async def test_the_result_carries_the_counts_the_completion_reported(self) -> None:
        made, _completion = simulator(["ok"])
        result = await made.next_user_message([("go", "reply")])
        assert (result.info.input_tokens, result.info.output_tokens) == SCRIPTED_TOKENS

    async def test_the_result_carries_the_cache_buckets_the_completion_reported(self) -> None:
        made = ModelUserSimulator(ScriptedCompletion(["ok"], cache=(30, 100)), sim_config(), TASK, "start")
        result = await made.next_user_message([("go", "reply")])
        assert (result.info.cache_creation, result.info.cache_read) == (30, 100)

    @pytest.mark.parametrize("cut", ["max_tokens", None])
    async def test_the_result_carries_why_the_completion_was_cut(self, cut: str | None) -> None:
        made = ModelUserSimulator(ScriptedCompletion(["now delete the"], cut=cut), sim_config(), TASK, "start")
        assert (await made.next_user_message([("go", "reply")])).cut == cut

    async def test_a_completion_that_reported_no_usage_leaves_every_count_unmeasured(self) -> None:
        class NoUsage(ScriptedCompletion):
            async def complete(self, **request: Any) -> CompletionResult:
                return replace(await super().complete(**request), usage=None)

        made = ModelUserSimulator(NoUsage(["ok"]), sim_config(), TASK, "start")
        info = (await made.next_user_message([("go", "reply")])).info
        assert (info.input_tokens, info.output_tokens, info.cache_creation, info.cache_read) == (None,) * 4

    def test_the_model_is_the_one_the_config_pinned(self) -> None:
        """Never one a route chose: an A/B over the subject must not vary the interlocutor."""
        made, _completion = simulator(["ok"])
        assert made.model == sim_config().model


class TestReferenceNotLeaked:
    """The task's reference solution must never reach the simulator. The prompt builder has no
    channel for it, and this is what pins that a regression would fail loudly.
    """

    MARKER = "SECRET_REFERENCE_0xDEADBEEF_MUST_NOT_LEAK"

    def test_reference_field_never_flows_into_prompt_builder(self) -> None:
        """There is no ``reference`` parameter, so passing one is a `TypeError`, not a leak."""
        config = sim_config(persona="BA", goal="ship a flow")
        with pytest.raises(TypeError):
            simulator_system_prompt(config, PLAIN, None, reference=self.MARKER)  # type: ignore[call-arg]
        assert self.MARKER not in simulator_system_prompt(config, PLAIN, None)

    def test_the_slot_a_description_travels_on_refuses_a_bare_string(self) -> None:
        """A keyword cannot leak it; a POSITIONAL argument could, so the slot has its own type.

        `TaskDescription` is what both the builder and the simulator take, so a caller reaching
        for any other string of the task — a rubric, a criterion, a rendered reference — is a
        type error at the call site rather than a leak at run time (arch#dialog).
        """
        hints = get_type_hints(simulator_system_prompt)
        assert hints["task_description"] is TaskDescription
        assert get_type_hints(ModelUserSimulator.__init__)["task_description"] is TaskDescription

    def test_the_one_place_it_is_made_reads_the_description_and_nothing_else(self) -> None:
        task = TaskDefinition(
            task_id="t",
            description="Build the invoice flow.",
            initial_prompt="Start here.",
            reference=ReferenceSource(directory=self.MARKER),
            success_criteria=[],
        )
        assert description_of(task) == "Build the invoice flow."
        assert self.MARKER not in simulator_system_prompt(sim_config(), description_of(task), None)

    async def test_simulator_never_sees_reference_except_from_the_agent_itself(self) -> None:
        """Drive a short dialog: nothing the framework sends carries the reference."""
        made, completion = simulator(["opener", STOP], initial_prompt=None)
        await made.next_user_message([])
        await made.next_user_message([("opener", f"coding agent reply mentioning {self.MARKER}")])
        assert self.MARKER not in made.system_prompt
        assert all(self.MARKER not in system for system in completion.systems)
        assert any(self.MARKER in message.text for messages in completion.sent for message in messages), (
            "test sanity: the secret must come from the fake agent reply, not from the simulator plumbing"
        )


class TestLifecycle:
    """A scripted simulator has no lifecycle beyond its script."""

    async def test_a_scripted_simulator_asked_past_its_script_raises(self) -> None:
        scripted = ScriptedUserSimulator(["one"])
        await scripted.next_user_message([])
        with pytest.raises(RuntimeError, match="a 2th was asked"):
            await scripted.next_user_message([("one", "reply")])


def stop_config(**overrides: Any) -> SimulationConfig:
    fields: dict[str, Any] = {
        "enabled": True,
        "persona": "p",
        "goal": "g",
        "max_turns": 5,
        "stop_on_criteria_pass": False,
        "check_criteria": "end_of_dialog",
    }
    return SimulationConfig(**(fields | overrides))


class TestEvaluateStop:
    """`evaluate_stop` returns a `DialogStopReason | None`.

    A reason IS the decision, so the two cannot disagree. Stop-token detection lives at the call
    site, on the fresh utterance.
    """

    def test_keeps_going_when_nothing_triggers(self) -> None:
        assert evaluate_stop(stop_config(), turns_completed=1, total_tokens_used=0, criteria_all_passed=False) is None

    def test_max_turns_hit(self) -> None:
        decision = evaluate_stop(
            stop_config(max_turns=3), turns_completed=3, total_tokens_used=0, criteria_all_passed=False
        )
        assert decision == "max_turns"

    def test_criteria_pass_with_early_stop(self) -> None:
        config = stop_config(stop_on_criteria_pass=True, check_criteria="every_turn")
        decision = evaluate_stop(config, turns_completed=1, total_tokens_used=0, criteria_all_passed=True)
        assert decision == "criteria_passed"

    def test_criteria_pass_ignored_when_early_stop_disabled(self) -> None:
        config = stop_config(stop_on_criteria_pass=False)
        assert evaluate_stop(config, turns_completed=1, total_tokens_used=0, criteria_all_passed=True) is None

    def test_budget_exhausted(self) -> None:
        config = stop_config(max_total_tokens=100)
        decision = evaluate_stop(config, turns_completed=1, total_tokens_used=150, criteria_all_passed=False)
        assert decision == "budget"

    def test_the_budget_is_reached_exactly(self) -> None:
        """``>=``: the budget is spent, not overspent."""
        config = stop_config(max_total_tokens=100)
        decision = evaluate_stop(config, turns_completed=1, total_tokens_used=100, criteria_all_passed=False)
        assert decision == "budget"

    def test_precedence_criteria_over_max_turns(self) -> None:
        config = stop_config(stop_on_criteria_pass=True, check_criteria="every_turn", max_turns=3)
        decision = evaluate_stop(config, turns_completed=3, total_tokens_used=0, criteria_all_passed=True)
        assert decision == "criteria_passed"

    def test_precedence_max_turns_over_budget(self) -> None:
        config = stop_config(max_turns=2, max_total_tokens=100)
        decision = evaluate_stop(config, turns_completed=2, total_tokens_used=200, criteria_all_passed=False)
        assert decision == "max_turns"

    def test_the_default_budget_stops_a_runaway_dialog(self) -> None:
        config = stop_config(max_turns=100)
        below = DEFAULT_DIALOG_TOKEN_BUDGET - 1
        assert evaluate_stop(config, turns_completed=1, total_tokens_used=below, criteria_all_passed=False) is None
        decision = evaluate_stop(
            config, turns_completed=1, total_tokens_used=DEFAULT_DIALOG_TOKEN_BUDGET, criteria_all_passed=False
        )
        assert decision == "budget"

    def test_a_null_budget_never_stops_the_dialog(self) -> None:
        config = stop_config(max_turns=100, max_total_tokens=None)
        decision = evaluate_stop(config, turns_completed=1, total_tokens_used=10**12, criteria_all_passed=False)
        assert decision is None


class TestTheScriptedUser:
    """`ScriptedUser`: the authored turns in order, with no model behind them."""

    async def test_it_returns_the_turns_in_order_by_the_history_length(self) -> None:
        user = ScriptedUser(["first", "second"])
        opener = await user.next_user_message([])
        follow_up = await user.next_user_message([("first", "reply")])
        assert [(opener.text, opener.raw_text), (follow_up.text, follow_up.raw_text)] == [
            ("first", "first"),
            ("second", "second"),
        ]

    async def test_no_model_speaks_and_no_stop_is_requested(self) -> None:
        user = ScriptedUser(["only"])
        result = await user.next_user_message([])
        assert user.model is None
        assert result.info == SimulatorInfo(model=None, stop_requested=False)

    async def test_asked_past_the_script_it_raises(self) -> None:
        with pytest.raises(IndexError):
            await ScriptedUser(["only"]).next_user_message([("only", "reply")])

    def test_the_scripts_length_is_the_turn_cap(self) -> None:
        config = SimulationConfig(enabled=True, turns=["a", "b", "c"])
        assert evaluate_stop(config, turns_completed=2, total_tokens_used=0, criteria_all_passed=False) is None
        decision = evaluate_stop(config, turns_completed=3, total_tokens_used=0, criteria_all_passed=False)
        assert decision == "max_turns"


class TestStripStopToken:
    """`strip_stop_token`."""

    def test_removes_token(self) -> None:
        assert strip_stop_token("Thanks. <<<END>>>", "<<<END>>>") == "Thanks."

    def test_no_token_returns_unchanged(self) -> None:
        assert strip_stop_token("Thanks.", "<<<END>>>") == "Thanks."

    def test_strips_surrounding_whitespace(self) -> None:
        assert strip_stop_token("   <<<END>>>   ", "<<<END>>>") == ""
