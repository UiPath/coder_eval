"""Tests for the agent implementations."""

import logging
import tempfile
import time
from pathlib import Path
from typing import ClassVar
from unittest.mock import MagicMock, patch

import pytest
from claude_agent_sdk import ClaudeAgentOptions, ProcessError

from coder_eval.agent import AgentState
from coder_eval.agents.claude_code_agent import MAX_INLINE_SYSTEM_PROMPT_BYTES, ClaudeCodeAgent
from coder_eval.errors import AgentCrashError, TurnTimeoutError
from coder_eval.models import (
    AgentJudgeCriterion,
    AgentKind,
    ApiRoute,
    BedrockRoute,
    DirectRoute,
    LiteLLMRoute,
    parse_agent_config,
)


def test_claude_agent_initialization():
    """Test that Claude agent can be initialized."""
    config = parse_agent_config(
        type=AgentKind.CLAUDE_CODE,
        permission_mode="acceptEdits",
        allowed_tools=["Read", "Write", "Bash"],
    )

    agent = ClaudeCodeAgent(config)

    assert agent.config == config
    assert agent.client is None
    assert agent.get_state() == AgentState.WORKING


def test_pending_turn_defaults_to_none():
    """Fresh agent has pending_turn = None (slot is empty at rest)."""
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits")
    agent = ClaudeCodeAgent(config)
    assert agent.pending_turn is None


@pytest.mark.asyncio
async def test_discard_pending_turn_clears_slot_and_decrements():
    """discard_pending_turn clears the slot and rolls back _iteration once."""
    from coder_eval.models import TurnRecord

    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits")
    agent = ClaudeCodeAgent(config)

    partial = TurnRecord(iteration=1, user_input="p", agent_output="<partial>", crashed=True)
    agent._iteration = 1
    agent.pending_turn = partial

    await agent.discard_pending_turn()

    assert agent.pending_turn is None
    assert agent._iteration == 0


@pytest.mark.asyncio
async def test_discard_pending_turn_idempotent():
    """discard_pending_turn is a no-op when pending_turn is already None."""
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits")
    agent = ClaudeCodeAgent(config)

    assert agent.pending_turn is None
    assert agent._iteration == 0

    # First call: nothing to discard — counter must not go negative.
    await agent.discard_pending_turn()
    assert agent.pending_turn is None
    assert agent._iteration == 0

    # Second call after a real discard: still a no-op.
    from coder_eval.models import TurnRecord

    partial = TurnRecord(iteration=2, user_input="p", agent_output="<partial>", crashed=True)
    agent._iteration = 2
    agent.pending_turn = partial
    await agent.discard_pending_turn()  # real discard
    await agent.discard_pending_turn()  # idempotent second call
    assert agent.pending_turn is None
    assert agent._iteration == 1  # decremented once, not twice


@pytest.mark.asyncio
async def test_discard_pending_turn_rolls_back_when_partial_build_failed():
    """If _set_pending swallowed an exception and left pending_turn=None, discard
    must still roll back the iteration counter.

    Pins: the rollback fires on ``_iteration_was_incremented`` even when
    ``pending_turn`` is None (the two signals are OR'd), so a swallowed
    partial-build exception cannot drift ``_iteration`` higher on every double-failure.
    """
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits")
    agent = ClaudeCodeAgent(config)

    # Simulate communicate() incrementing the counter and then crashing before
    # _set_pending could finish (partial-build exception swallowed → pending_turn None).
    agent._iteration = 5
    agent._iteration_was_incremented = True
    agent.pending_turn = None

    await agent.discard_pending_turn()
    assert agent._iteration == 4, "rollback must fire even when pending_turn is None"
    assert agent._iteration_was_incremented is False

    # Second call is idempotent — neither signal fires.
    await agent.discard_pending_turn()
    assert agent._iteration == 4


@pytest.mark.asyncio
async def test_stop_clears_pending_turn():
    """stop() clears pending_turn so stale partials don't leak between runs."""
    import tempfile

    from coder_eval.models import TurnRecord

    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits")
    agent = ClaudeCodeAgent(config)

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir)
        partial = TurnRecord(iteration=1, user_input="p", agent_output="<partial>", crashed=True)
        agent.pending_turn = partial

        await agent.stop()

    assert agent.pending_turn is None


@pytest.mark.asyncio
async def test_claude_agent_start():
    """Test that Claude agent can be started."""
    config = parse_agent_config(
        type=AgentKind.CLAUDE_CODE,
        permission_mode="acceptEdits",
        allowed_tools=["Read", "Write"],
    )

    agent = ClaudeCodeAgent(config)

    # Create a temporary working directory
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir)

        assert agent.working_directory == Path(tmpdir)
        # Client is created per-communicate call, not stored
        assert agent.get_state() == AgentState.WORKING

        # Clean up
        await agent.stop()


def test_claude_agent_disallowed_tools_passed_to_sdk_options():
    """Test that disallowed_tools from AgentConfig reaches ClaudeAgentOptions."""
    config = parse_agent_config(
        type=AgentKind.CLAUDE_CODE,
        permission_mode="acceptEdits",
        allowed_tools=["Read", "Write", "Bash"],
        disallowed_tools=["TodoWrite", "Agent"],
    )

    agent = ClaudeCodeAgent(config)
    assert agent.config.disallowed_tools == ["TodoWrite", "Agent"]


def test_claude_agent_disallowed_tools_defaults_to_none():
    """Test that disallowed_tools defaults to None when not specified."""
    config = parse_agent_config(
        type=AgentKind.CLAUDE_CODE,
        permission_mode="acceptEdits",
    )

    agent = ClaudeCodeAgent(config)
    assert agent.config.disallowed_tools is None


async def _capture_sdk_options(
    agent: ClaudeCodeAgent,
    *,
    env_path_prepend: list[str] | None = None,
    max_turns: int | None = None,
) -> list[ClaudeAgentOptions]:
    """Run one communicate() turn with a mocked query() and return captured options list."""
    import tempfile

    captured_options: list[ClaudeAgentOptions] = []

    class ResultMessage:
        def __init__(self, session_id: str = "s-1") -> None:
            self.session_id = session_id
            self.usage = {"input_tokens": 1, "output_tokens": 1}
            self.total_cost_usd = 0.0
            self.num_turns = 1
            self.is_error = False
            self.result = "Done"

    class AssistantMessage:
        def __init__(self) -> None:
            self.content = "ok"
            self.model = "mock-model"

    async def mock_query(prompt, options, transport=None):
        captured_options.append(options)
        yield AssistantMessage()
        yield ResultMessage()

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir, env_path_prepend=env_path_prepend)
        with patch("coder_eval.agents.claude_code_agent.query", mock_query):
            await agent.communicate("hello", max_turns=max_turns)

    return captured_options


@pytest.mark.asyncio
async def test_claude_agent_max_turns_kwarg_reaches_sdk_options():
    """`communicate(max_turns=N)` propagates N to ClaudeAgentOptions.max_turns.

    Regression-guard for the Phase-1 refactor: max_turns is a per-call argument
    (mirrors `timeout`), not a stored field on the agent.
    """
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits")
    agent = ClaudeCodeAgent(config)

    captured_options = await _capture_sdk_options(agent, max_turns=42)
    assert captured_options[0].max_turns == 42


@pytest.mark.asyncio
async def test_claude_agent_max_turns_default_is_none():
    """Without an explicit max_turns kwarg, ClaudeAgentOptions.max_turns is None (SDK default)."""
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits")
    agent = ClaudeCodeAgent(config)

    captured_options = await _capture_sdk_options(agent)
    assert captured_options[0].max_turns is None


@pytest.mark.asyncio
async def test_claude_agent_tool_search_always_disallowed_when_config_empty():
    """ToolSearch is always injected into disallowed_tools even when config specifies none."""
    config = parse_agent_config(
        type=AgentKind.CLAUDE_CODE,
        permission_mode="acceptEdits",
    )
    agent = ClaudeCodeAgent(config)

    captured_options = await _capture_sdk_options(agent)

    assert captured_options[0].disallowed_tools == ["ToolSearch"]
    # Config itself must not be mutated.
    assert agent.config.disallowed_tools is None


@pytest.mark.asyncio
async def test_claude_agent_tool_search_appended_to_user_disallowed_tools():
    """User-specified disallowed_tools are preserved and ToolSearch is appended."""
    config = parse_agent_config(
        type=AgentKind.CLAUDE_CODE,
        permission_mode="acceptEdits",
        disallowed_tools=["TodoWrite", "Agent"],
    )
    agent = ClaudeCodeAgent(config)

    captured_options = await _capture_sdk_options(agent)

    assert captured_options[0].disallowed_tools == ["TodoWrite", "Agent", "ToolSearch"]
    # Config itself must not be mutated.
    assert agent.config.disallowed_tools == ["TodoWrite", "Agent"]


@pytest.mark.asyncio
async def test_claude_agent_tool_search_not_duplicated():
    """If user already lists ToolSearch, it is not duplicated."""
    config = parse_agent_config(
        type=AgentKind.CLAUDE_CODE,
        permission_mode="acceptEdits",
        disallowed_tools=["ToolSearch", "Agent"],
    )
    agent = ClaudeCodeAgent(config)

    captured_options = await _capture_sdk_options(agent)

    assert captured_options[0].disallowed_tools == ["ToolSearch", "Agent"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("allowed", "disallowed", "expected"),
    [
        (["Bash", "Read"], None, ["ToolSearch", "WebSearch", "WebFetch"]),
        (["Bash", "WebFetch(domain:example.com)"], None, ["ToolSearch", "WebSearch"]),
        (None, None, ["ToolSearch"]),
        (["Bash"], ["WebFetch"], ["WebFetch", "ToolSearch", "WebSearch"]),
        (None, ["WebFetch(domain:example.com)"], ["WebFetch(domain:example.com)", "ToolSearch"]),
    ],
)
async def test_claude_agent_disallows_the_web_tools_allowed_tools_leaves_out(allowed, disallowed, expected):
    """allowed_tools only pre-approves, so a web tool it leaves out is removed through disallowed_tools."""
    config = parse_agent_config(
        type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits", allowed_tools=allowed, disallowed_tools=disallowed
    )
    captured_options = await _capture_sdk_options(ClaudeCodeAgent(config))
    assert captured_options[0].disallowed_tools == expected


@pytest.mark.asyncio
async def test_the_default_agent_judge_has_no_web_tools():
    """bypassPermissions would run a web tool the judge's allowlist leaves out, so the agent removes it."""
    judge = AgentJudgeCriterion(description="x", prompt="grade").agent
    assert judge.permission_mode == "bypassPermissions"
    captured_options = await _capture_sdk_options(ClaudeCodeAgent(judge))
    assert {"WebSearch", "WebFetch"} <= set(captured_options[0].disallowed_tools)


@pytest.mark.asyncio
async def test_claude_agent_cwd_uses_posix_form():
    """ClaudeAgentOptions.cwd uses forward slashes so bash redirects on Windows don't lose backslashes.

    Anchors the `as_posix()` choice in claude_code_agent.py: bash subprocesses on Windows strip
    backslashes from unquoted paths (e.g. `> D:\\foo\\bar` writes to "Dfoobar"), so the SDK must
    receive a POSIX-style path. On Linux the value is unchanged, so the assertion holds on both
    platforms.
    """
    from pathlib import Path

    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits")
    agent = ClaudeCodeAgent(config)

    captured_options = await _capture_sdk_options(agent)

    cwd = captured_options[0].cwd
    assert isinstance(cwd, str)
    assert "\\" not in cwd, f"cwd must use POSIX separators, got: {cwd!r}"
    # Cross-check: a Path roundtrip on the captured cwd matches the agent's working dir.
    assert Path(cwd) == agent.working_directory


@pytest.mark.asyncio
async def test_claude_agent_env_path_prepend_propagates_to_sdk_options(monkeypatch):
    """start(env_path_prepend=[...]) -> ClaudeAgentOptions.env['PATH'] is prefixed in order.

    End-to-end check that the orchestrator->agent wiring works: directories passed at
    start() time appear (in order, with the parent PATH appended) on the SDK env so the
    subprocess can shadow real CLIs with sandbox mocks.
    """
    import os

    monkeypatch.setenv("PATH", "/parent/bin")
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits")
    agent = ClaudeCodeAgent(config)

    captured_options = await _capture_sdk_options(agent, env_path_prepend=["/sandbox/mocks", "/sandbox/bins"])

    sdk_path = captured_options[0].env["PATH"]
    assert sdk_path == f"/sandbox/mocks{os.pathsep}/sandbox/bins{os.pathsep}/parent/bin"


@pytest.mark.asyncio
async def test_claude_agent_no_env_path_prepend_is_default(monkeypatch):
    """Omitting env_path_prepend at start() leaves PATH equal to the parent PATH."""
    monkeypatch.setenv("PATH", "/parent/bin")
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits")
    agent = ClaudeCodeAgent(config)

    captured_options = await _capture_sdk_options(agent)

    assert captured_options[0].env["PATH"] == "/parent/bin"


@pytest.mark.asyncio
async def test_claude_settings_dict_serialized_to_json():
    """Dict claude_settings is JSON-serialized before passing to ClaudeAgentOptions.settings."""
    import json

    settings = {"permissions": {"deny": ["Read(/some/path/**)"]}}
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, claude_settings=settings)
    agent = ClaudeCodeAgent(config)

    captured_options = await _capture_sdk_options(agent)

    assert captured_options[0].settings == json.dumps(settings)


@pytest.mark.asyncio
async def test_claude_settings_string_passthrough():
    """String claude_settings is passed through unchanged (treated as a file path by the SDK)."""
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, claude_settings="/path/to/settings.json")
    agent = ClaudeCodeAgent(config)

    captured_options = await _capture_sdk_options(agent)

    assert captured_options[0].settings == "/path/to/settings.json"


@pytest.mark.asyncio
async def test_claude_settings_none_default():
    """When claude_settings is None (default), ClaudeAgentOptions.settings is None."""
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE)
    agent = ClaudeCodeAgent(config)

    captured_options = await _capture_sdk_options(agent)

    assert captured_options[0].settings is None


def _transport_command(options: ClaudeAgentOptions) -> list[str]:
    """Render captured ClaudeAgentOptions into the actual CLI argv.

    The dict-shape assertions pin the values we set; this pins the argv half of
    the SDK contract (which flag the transport emits) — the surface the original
    replace-vs-append bug lived on — and survives an SDK TypedDict reshape.
    Note ``exclude_dynamic_sections`` never reaches argv: the SDK sends it as a
    control-protocol ``excludeDynamicSections`` initialize field, which this
    helper cannot see.
    """
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    options.cli_path = "claude"
    return SubprocessCLITransport(prompt="x", options=options)._build_command()


@pytest.mark.asyncio
async def test_system_prompt_appends_to_claude_code_preset():
    """system_prompt keeps the Claude Code default prompt and appends via the SDK preset."""
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, system_prompt="You are a coding agent.")
    agent = ClaudeCodeAgent(config)

    captured_options = await _capture_sdk_options(agent)

    assert captured_options[0].system_prompt == {
        "type": "preset",
        "preset": "claude_code",
        "exclude_dynamic_sections": True,
        "append": "You are a coding agent.",
    }
    cmd = _transport_command(captured_options[0])
    assert "--append-system-prompt" in cmd
    assert "--system-prompt" not in cmd


@pytest.mark.asyncio
async def test_system_prompt_unset_sends_bare_preset():
    """No system_prompt -> the bare claude_code preset, which the transport renders
    as NO system-prompt flag (the CLI default). Passing None instead would emit
    `--system-prompt \"\"` — an explicit EMPTY prompt that loses the default."""
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE)
    agent = ClaudeCodeAgent(config)

    captured_options = await _capture_sdk_options(agent)

    assert captured_options[0].system_prompt == {
        "type": "preset",
        "preset": "claude_code",
        "exclude_dynamic_sections": True,
    }
    cmd = _transport_command(captured_options[0])
    assert "--append-system-prompt" not in cmd
    assert "--system-prompt" not in cmd


@pytest.mark.asyncio
@pytest.mark.parametrize("blank", ["", "   \n\t "])
async def test_blank_system_prompt_is_treated_as_unset(blank: str):
    """A blank system_prompt is no prompt at all: it normalizes to None, so the bare
    preset goes out with no `append` key rather than an empty appended section."""
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, system_prompt=blank)
    assert config.system_prompt is None
    agent = ClaudeCodeAgent(config)

    captured_options = await _capture_sdk_options(agent)

    assert captured_options[0].system_prompt == {
        "type": "preset",
        "preset": "claude_code",
        "exclude_dynamic_sections": True,
    }


@pytest.mark.asyncio
async def test_system_prompt_mode_replace_sends_plain_string():
    """system_prompt_mode='replace' (the judge seam) sends the configured prompt as
    the ENTIRE system prompt — no preset, no coding-agent persona."""
    config = parse_agent_config(
        type=AgentKind.CLAUDE_CODE, system_prompt="You are a strict grader.", system_prompt_mode="replace"
    )
    agent = ClaudeCodeAgent(config)

    captured_options = await _capture_sdk_options(agent)

    assert captured_options[0].system_prompt == "You are a strict grader."
    cmd = _transport_command(captured_options[0])
    assert "--system-prompt" in cmd
    assert "--append-system-prompt" not in cmd


def test_environment_info_reports_system_prompt_semantics():
    """The resolved system_prompt_mode lands in run.json (environment_info) so
    trend dashboards can segment runs by prompt regime instead of pooling
    pre-/post-append-semantics scores."""
    default_agent = ClaudeCodeAgent(parse_agent_config(type=AgentKind.CLAUDE_CODE))
    assert default_agent.get_environment_info() == {"system_prompt_semantics": "append"}

    judge_like = ClaudeCodeAgent(
        parse_agent_config(type=AgentKind.CLAUDE_CODE, system_prompt="grader", system_prompt_mode="replace")
    )
    assert judge_like.get_environment_info() == {"system_prompt_semantics": "replace"}


def test_every_registered_agent_reports_prompt_semantics():
    """REPORT_SCHEMA.md says an ABSENT marker means one thing only — a run from
    before the marker existed. That holds only if every agent emits it, so the
    base supplies 'unknown' for agents (in-tree NoOp, out-of-tree SPI) that
    declare no regime."""
    from coder_eval.agents.noop_agent import NoOpAgent

    noop = NoOpAgent(parse_agent_config(type=AgentKind.NONE))
    assert noop.get_environment_info()["system_prompt_semantics"] == "unknown"

    class PluginAgent(NoOpAgent):
        """Stand-in for an out-of-tree agent that overrides the hook."""

        def get_environment_info(self) -> dict[str, object]:
            return {**super().get_environment_info(), "plugin_endpoint": "example.invalid"}

    assert PluginAgent(parse_agent_config(type=AgentKind.NONE)).get_environment_info() == {
        "system_prompt_semantics": "unknown",
        "plugin_endpoint": "example.invalid",
    }


def test_replace_mode_without_prompt_fails_open_and_warns(caplog):
    """Defense in depth: the config validator rejects this pair at load, so reaching
    the agent means a mutated or hand-built config. Fail OPEN to append — never send
    an empty entire system prompt — and warn so the downgrade shows up in task.log
    rather than only in run.json."""
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, system_prompt="x", system_prompt_mode="replace")
    # Bypass validate_assignment the way only a hand-built/mutated config could.
    object.__setattr__(config, "system_prompt", None)
    agent = ClaudeCodeAgent(config)

    with caplog.at_level(logging.WARNING):
        assert agent._resolve_system_prompt() == {
            "type": "preset",
            "preset": "claude_code",
            "exclude_dynamic_sections": True,
        }

    assert "falling back to the claude_code preset" in caplog.text
    # Warned once per agent, not once per query: the resolver runs on every turn.
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        agent._resolve_system_prompt()
    assert "falling back to the claude_code preset" not in caplog.text


@pytest.mark.parametrize("blank", ["", "   "])
def test_system_prompt_mode_replace_requires_a_non_blank_prompt(blank: str):
    """The fourth cell of the mode x prompt matrix: 'replace' with no usable prompt is
    rejected at config validation — otherwise the options builder would fall back to
    the preset (append regime) while run.json recorded 'replace'. A blank prompt is
    normalized to None first, so it is rejected here too rather than sending an empty
    entire system prompt.

    The system_prompt_file cell is covered end-to-end through load_task in
    tests/test_resolve_task_files.py — asserting construction alone would not exercise
    the loader's field swap, which is where this combination actually resolves.
    """
    import pydantic

    with pytest.raises(pydantic.ValidationError, match="system_prompt_mode='replace' requires"):
        parse_agent_config(type=AgentKind.CLAUDE_CODE, system_prompt_mode="replace")

    with pytest.raises(pydantic.ValidationError, match="system_prompt_mode='replace' requires"):
        parse_agent_config(type=AgentKind.CLAUDE_CODE, system_prompt=blank, system_prompt_mode="replace")


class TestSystemPromptOverTheArgvLimit:
    """Linux refuses one argv string over 131072 bytes, so a prompt past
    MAX_INLINE_SYSTEM_PROMPT_BYTES must reach the CLI through a file."""

    @staticmethod
    async def _turn_argv(agent: ClaudeCodeAgent) -> tuple[list[str], dict[str, str]]:
        """Run one mocked turn; return the CLI argv and every prompt file's text, read at spawn time."""
        argv: list[str] = []
        files: dict[str, str] = {}

        class ResultMessage:
            session_id, num_turns, is_error, result, total_cost_usd = "s-1", 1, False, "Done", 0.0
            usage: ClassVar[dict[str, int]] = {"input_tokens": 1, "output_tokens": 1}

        async def mock_query(prompt, options, transport=None):
            argv.extend(_transport_command(options))
            for flag in ("--system-prompt-file", "--append-system-prompt-file"):
                if flag in argv:
                    path = argv[argv.index(flag) + 1]
                    files[flag] = Path(path).read_bytes().decode("utf-8")
            yield ResultMessage()

        with tempfile.TemporaryDirectory() as tmpdir:
            await agent.start(tmpdir)
            with patch("coder_eval.agents.claude_code_agent.query", mock_query):
                await agent.communicate("hello")
        return argv, files

    @staticmethod
    def _agent(prompt: str, mode: str) -> ClaudeCodeAgent:
        return ClaudeCodeAgent(
            parse_agent_config(type=AgentKind.CLAUDE_CODE, system_prompt=prompt, system_prompt_mode=mode)
        )

    @pytest.mark.asyncio
    async def test_a_large_replace_prompt_goes_by_system_prompt_file(self):
        prompt = "persona line\n" * (MAX_INLINE_SYSTEM_PROMPT_BYTES // 10)
        agent = self._agent(prompt, "replace")

        argv, files = await self._turn_argv(agent)

        assert all(prompt not in arg for arg in argv)
        assert "--system-prompt" not in argv
        assert files == {"--system-prompt-file": prompt}
        sent = agent.get_sdk_options()
        assert sent is not None and sent["system_prompt"]["type"] == "file"
        assert not Path(sent["system_prompt"]["path"]).exists(), "the file outlives its turn"
        assert agent.get_environment_info() == {
            "system_prompt_semantics": "replace",
            "system_prompt_delivery": "file",
        }

    @pytest.mark.asyncio
    async def test_a_large_append_prompt_goes_by_append_system_prompt_file(self):
        prompt = "rule\n" * (MAX_INLINE_SYSTEM_PROMPT_BYTES // 4)
        agent = self._agent(prompt, "append")

        argv, files = await self._turn_argv(agent)

        assert all(prompt not in arg for arg in argv)
        assert "--append-system-prompt" not in argv
        assert "--system-prompt-file" not in argv
        assert files == {"--append-system-prompt-file": prompt}
        sent = agent.get_sdk_options()
        assert sent is not None
        assert sent["system_prompt"] == {"type": "preset", "preset": "claude_code", "exclude_dynamic_sections": True}
        assert not Path(sent["extra_args"]["append-system-prompt-file"]).exists(), "the file outlives its turn"
        assert agent.get_environment_info() == {
            "system_prompt_semantics": "append",
            "system_prompt_delivery": "file",
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["replace", "append"])
    async def test_a_prompt_at_the_limit_stays_inline(self, mode: str):
        prompt = "x" * MAX_INLINE_SYSTEM_PROMPT_BYTES
        agent = self._agent(prompt, mode)

        argv, files = await self._turn_argv(agent)

        assert prompt in argv
        assert files == {}
        assert agent.get_environment_info() == {"system_prompt_semantics": mode}

    @pytest.mark.asyncio
    async def test_the_limit_counts_utf8_bytes_not_characters(self):
        prompt = "é" * (MAX_INLINE_SYSTEM_PROMPT_BYTES // 2 + 1)
        assert len(prompt) < MAX_INLINE_SYSTEM_PROMPT_BYTES

        argv, files = await self._turn_argv(self._agent(prompt, "replace"))

        assert prompt not in argv
        assert files == {"--system-prompt-file": prompt}


@pytest.mark.asyncio
async def test_sdk_options_forwarded_to_sdk():
    """An sdk_options key (e.g. effort) is splatted into ClaudeAgentOptions."""
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, sdk_options={"effort": "medium"})
    agent = ClaudeCodeAgent(config)

    captured_options = await _capture_sdk_options(agent)

    assert captured_options[0].effort == "medium"


@pytest.mark.asyncio
async def test_sdk_options_empty_dict_default():
    """When sdk_options is unset (default {}), the SDK gets no extra kwargs."""
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE)
    agent = ClaudeCodeAgent(config)
    assert config.sdk_options == {}

    captured_options = await _capture_sdk_options(agent)

    # effort defaults on the SDK side when not passed.
    assert captured_options[0].effort is None


def test_sdk_options_unknown_key_rejected():
    """A key not present on ClaudeAgentOptions is rejected at validation time."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="not a ClaudeAgentOptions field"):
        parse_agent_config(type=AgentKind.CLAUDE_CODE, sdk_options={"not_a_real_field": 1})


def test_sdk_options_framework_managed_key_rejected():
    """A framework-managed key (e.g. model) cannot be set via sdk_options."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="framework-managed"):
        parse_agent_config(type=AgentKind.CLAUDE_CODE, sdk_options={"model": "opus"})


@pytest.mark.parametrize(
    "key",
    [
        "hooks",
        "mcp_servers",
        "cli_path",
        "extra_args",
        "agents",
        "can_use_tool",
        "permission_prompt_tool_name",
        "tools",
        "sandbox",
        "skills",
        "add_dirs",
    ],
)
def test_sdk_options_security_critical_key_rejected(key):
    """Security-critical SDK fields are framework-managed.

    Allowing these via sdk_options would re-open the security holes that
    agent_judge specifically closes with setting_sources=[] — see
    `criteria/agent_judge.py` SECURITY comment.
    """
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="framework-managed"):
        parse_agent_config(type=AgentKind.CLAUDE_CODE, sdk_options={key: "x"})


def test_sdk_options_validates_on_assignment():
    """validate_assignment re-runs the field validator on attribute writes."""
    from pydantic import ValidationError

    config = parse_agent_config(type=AgentKind.CLAUDE_CODE)
    with pytest.raises(ValidationError, match="not a ClaudeAgentOptions field"):
        config.sdk_options = {"bogus": 1}


def test_sdk_options_pydantic_round_trip():
    """AgentConfig with sdk_options survives model_dump -> model_validate cleanly.

    Locks in persistence integrity for EvaluationResult-style serialization
    paths that depend on Pydantic round-trip identity.
    """
    original = parse_agent_config(
        type=AgentKind.CLAUDE_CODE,
        sdk_options={"effort": "medium", "max_thinking_tokens": 1024},
    )
    dumped = original.model_dump()
    restored = parse_agent_config(**dumped)
    assert restored.sdk_options == {"effort": "medium", "max_thinking_tokens": 1024}
    assert restored == original


def test_claude_agent_message_formatting():
    """Test message formatting logic with real SDK message objects.

    Uses the actual claude-agent-sdk classes (not local mock classes with
    the same name) — the formatter now identifies messages via
    ``isinstance``, so mock classes that don't inherit from the SDK types
    would fall through to the unknown-type branch.
    """
    from claude_agent_sdk import AssistantMessage, ResultMessage
    from claude_agent_sdk.types import TextBlock

    config = parse_agent_config(
        type=AgentKind.CLAUDE_CODE,
        permission_mode="acceptEdits",
    )

    agent = ClaudeCodeAgent(config)

    # AssistantMessage with a single TextBlock — the canonical SDK shape.
    messages = [AssistantMessage(content=[TextBlock(text="Hello, world!")], model="claude")]
    formatted = agent._format_messages(messages)
    assert "[ASSISTANT] Hello, world!" in formatted

    # ResultMessage success.
    messages = [
        ResultMessage(
            subtype="success",
            duration_ms=0,
            duration_api_ms=0,
            is_error=False,
            num_turns=1,
            session_id="s",
            total_cost_usd=0.0,
            result="File written successfully",
        )
    ]
    formatted = agent._format_messages(messages)
    assert "[RESULT - SUCCESS] File written successfully" in formatted

    # ResultMessage error.
    messages = [
        ResultMessage(
            subtype="error",
            duration_ms=0,
            duration_api_ms=0,
            is_error=True,
            num_turns=1,
            session_id="s",
            total_cost_usd=0.0,
            result="File not found",
        )
    ]
    formatted = agent._format_messages(messages)
    assert "[RESULT - ERROR] File not found" in formatted


@pytest.mark.asyncio
async def test_claude_agent_lifecycle():
    """Test agent lifecycle (start -> stop)."""
    config = parse_agent_config(
        type=AgentKind.CLAUDE_CODE,
        permission_mode="acceptEdits",
    )

    agent = ClaudeCodeAgent(config)

    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        # Start
        await agent.start(tmpdir)
        # Client is created per-communicate call, not stored during lifecycle
        assert agent.get_state() == AgentState.WORKING

        # Stop
        await agent.stop()
        assert agent.client is None
        assert agent.get_state() == AgentState.FINISHED


def test_claude_agent_message_formatting_edge_cases():
    """Test message formatting with various SDK message types and edge cases.

    Uses real SDK classes throughout — the formatter now identifies messages
    via ``isinstance``, so SDK types and their subclasses (e.g.
    ``TaskStartedMessage`` extends ``SystemMessage``) are handled correctly
    without relying on string-name equality.
    """
    from claude_agent_sdk import (
        AssistantMessage,
        ResultMessage,
        SystemMessage,
        UserMessage,
    )
    from claude_agent_sdk.types import TextBlock

    config = parse_agent_config(
        type=AgentKind.CLAUDE_CODE,
        permission_mode="acceptEdits",
    )
    agent = ClaudeCodeAgent(config)

    def _make_assistant(text: str) -> AssistantMessage:
        return AssistantMessage(content=[TextBlock(text=text)], model="claude")

    def _make_result(text: str, *, is_error: bool = False) -> ResultMessage:
        return ResultMessage(
            subtype="error" if is_error else "success",
            duration_ms=0,
            duration_api_ms=0,
            is_error=is_error,
            num_turns=1,
            session_id="s",
            total_cost_usd=0.0,
            result=text,
        )

    # Test 1: Empty messages list
    assert agent._format_messages([]) == "[No output]"

    # Test 2: SystemMessage (filtered out)
    formatted = agent._format_messages([SystemMessage(subtype="init", data={})])
    assert formatted == "[No output]"

    # Test 3: UserMessage (filtered out)
    formatted = agent._format_messages([UserMessage(content="test")])
    assert formatted == "[No output]"

    # Test 4: tool_use stream event — duck-typed; the SDK doesn't export a
    # public StreamEvent class, so the formatter matches on attribute shape.
    class _ToolUseEvent:
        type = "tool_use"
        name = "Read"

    formatted = agent._format_messages([_ToolUseEvent()])
    assert "[TOOL USE] Read" in formatted

    # Test 5: Non-tool_use event of the same shape — falls through to the
    # unknown-tag branch, which surfaces "an unknown message type appeared"
    # via its class name.
    class _ThinkingEvent:
        type = "thinking"

    formatted = agent._format_messages([_ThinkingEvent()])
    assert formatted == "[_ThinkingEvent]"

    # Test 6: Unknown message type — only the type-name tag is emitted.
    # The body (``str(msg)``) is intentionally NOT included; see the long
    # docstring on ``_format_messages`` and
    # ``test_format_messages_unknown_type_does_not_leak_unbalanced_braces``
    # for the rationale.
    class CustomMessage:
        def __str__(self):
            return "custom content here"

    formatted = agent._format_messages([CustomMessage()])
    assert "[CustomMessage]" in formatted
    # Body must NOT leak — protects downstream JSON parsers from
    # truncated ``__repr__`` output with unmatched braces.
    assert "custom content" not in formatted

    # Test 7: Message without expected attributes (defensive getattr)
    class BareMessage:
        pass

    formatted = agent._format_messages([BareMessage()])
    assert "[BareMessage]" in formatted

    # Test 8: Multiple message types in sequence
    messages = [
        SystemMessage(subtype="init", data={}),  # Filtered
        UserMessage(content="user input"),  # Filtered
        _make_assistant("Hello from assistant"),
        _make_result("Operation successful", is_error=False),
        _ToolUseEvent(),
        _ThinkingEvent(),  # Now surfaced as ``[_ThinkingEvent]``
    ]
    formatted = agent._format_messages(messages)

    assert "[ASSISTANT] Hello from assistant" in formatted
    assert "[RESULT - SUCCESS] Operation successful" in formatted
    assert "[TOOL USE] Read" in formatted
    assert "SystemMessage" not in formatted
    assert "user input" not in formatted

    # Test 9: ResultMessage with error
    formatted = agent._format_messages([_make_result("File not found", is_error=True)])
    assert "[RESULT - ERROR] File not found" in formatted

    # Test 10: AssistantMessage with empty content
    formatted = agent._format_messages([AssistantMessage(content=[], model="claude")])
    assert formatted == "[No output]"

    # Test 11: Multiple AssistantMessages
    messages = [_make_assistant("First response"), _make_assistant("Second response")]
    formatted = agent._format_messages(messages)
    assert "[ASSISTANT] First response" in formatted
    assert "[ASSISTANT] Second response" in formatted
    assert formatted.count("[ASSISTANT]") == 2

    # Test 12: RateLimitEvent — an out-of-band throttling notice the SDK
    # interleaves into the stream. It is not transcript content, so it is skipped
    # (matched by class name) and does NOT surface as an "unhandled" tag/warning.
    class RateLimitEvent:
        pass

    formatted = agent._format_messages([RateLimitEvent()])
    assert formatted == "[No output]"
    # It also does not crowd out real content when interleaved.
    formatted = agent._format_messages([RateLimitEvent(), _make_assistant("still here")])
    assert formatted == "[ASSISTANT] still here"


def test_format_messages_system_message_subclasses_are_filtered():
    """SystemMessage SUBCLASSES (TaskStartedMessage, etc.) are filtered like SystemMessage itself.

    Pins: ``_format_messages`` drops a real SDK ``TaskStartedMessage`` (not a
    name-collision mock) without emitting a tag, and a verdict-shaped JSON
    literal in a sibling ``AssistantMessage`` survives intact.

    HAZARD: the SDK declares its task lifecycle messages as drop-in
    ``SystemMessage`` subclasses, so the filter must use ``isinstance``; a
    ``type(msg).__name__`` comparison sends them to the unknown-type branch.
    """
    from claude_agent_sdk import (
        AssistantMessage,
        ResultMessage,
        SystemMessage,
        TaskNotificationMessage,
        TaskStartedMessage,
    )
    from claude_agent_sdk.types import TextBlock

    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits")
    agent = ClaudeCodeAgent(config)

    # Sanity-check: the SDK classes still extend SystemMessage as the
    # docstring promises. If this regresses upstream, our isinstance
    # filter would silently revert to the buggy unknown-type path.
    assert issubclass(TaskStartedMessage, SystemMessage)
    assert issubclass(TaskNotificationMessage, SystemMessage)

    verdict_json = '{"score": 1.0, "rationale": "all good"}'

    messages = [
        TaskStartedMessage(
            subtype="task_started",
            data={
                "type": "system",
                "subtype": "task_started",
                "task_id": "abc-def-long-id",
                "message": "starting sub-task",
            },
            task_id="abc-def-long-id",
            description="starting sub-task",
            uuid="u",
            session_id="s",
            tool_use_id=None,
            task_type="general",
        ),
        TaskNotificationMessage(
            subtype="task_notification",
            data={"type": "system", "subtype": "task_notification"},
            task_id="abc-def-long-id",
            status="completed",
            output_file=None,
            summary=None,
            uuid="u",
            session_id="s",
            tool_use_id=None,
            usage=None,
        ),
        AssistantMessage(content=[TextBlock(text=verdict_json)], model="claude"),
        ResultMessage(
            subtype="success",
            duration_ms=0,
            duration_api_ms=0,
            is_error=False,
            num_turns=1,
            session_id="s",
            total_cost_usd=0.0,
            result=verdict_json,
        ),
    ]
    formatted = agent._format_messages(messages)

    # SystemMessage subclasses are silently filtered (no tag emitted).
    assert "TaskStartedMessage" not in formatted
    assert "TaskNotificationMessage" not in formatted

    # The verdict JSON survives, brace counts are balanced.
    assert formatted.count("{") == formatted.count("}")

    # Formatter contract: verdict JSON survives intact in the textual transcript
    # used for log auditing. The judge does not parse this output — it is
    # purely a human-readable artifact — but a regression that drops or
    # truncates the verdict text would still mask debugging signal.
    assert verdict_json in formatted


@pytest.mark.asyncio
async def test_claude_agent_process_error_includes_stderr():
    """Test that ProcessError is caught and its stderr is included in RuntimeError."""
    config = parse_agent_config(
        type=AgentKind.CLAUDE_CODE,
        permission_mode="acceptEdits",
    )
    agent = ClaudeCodeAgent(config)

    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir)

        # query() returns an async generator, so mock must be one too
        async def mock_query(*args, **kwargs):
            raise ProcessError("process failed", exit_code=1, stderr="Error: invalid config")
            yield  # makes this an async generator

        with (
            patch("coder_eval.agents.claude_code_agent.query", mock_query),
            pytest.raises(RuntimeError, match=r"CLI process failed \(exit code 1\): Error: invalid config"),
        ):
            await agent.communicate("do something")

        assert agent.get_state() == AgentState.ERROR


@pytest.mark.asyncio
async def test_claude_agent_process_error_no_stderr_at_all():
    """Test that ProcessError with no stderr and no stderr_lines shows sentinel message."""
    config = parse_agent_config(
        type=AgentKind.CLAUDE_CODE,
        permission_mode="acceptEdits",
    )
    agent = ClaudeCodeAgent(config)

    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir)

        async def mock_query(*args, **kwargs):
            raise ProcessError("process failed", exit_code=None, stderr=None)
            yield  # makes this an async generator

        with (
            patch("coder_eval.agents.claude_code_agent.query", mock_query),
            pytest.raises(RuntimeError, match=r"CLI process failed \(exit code None\): No stderr captured"),
        ):
            await agent.communicate("do something")


@pytest.mark.parametrize(
    ("detail", "status", "expected"),
    [
        ("Employees have a spending limit of $402 per trip.", None, "agent_crash"),
        ("HTTP 402 Payment Required", None, "agent_crash"),
        ("POST /respond → 402 Payment Required", 402, "agent_billing_error"),
        ("API Error: Request rejected (429) · capacity unavailable", 429, "agent_rate_limit"),
        ("Invalid invoice and payment 402", 401, "agent_auth_error"),
    ],
)
async def test_claude_process_failure_classifies_its_sdk_result(detail, status, expected, tmp_path):
    from claude_agent_sdk import ResultMessage

    from coder_eval.errors.categorization import categorize_error
    from coder_eval.errors.retry import should_retry

    agent = ClaudeCodeAgent(parse_agent_config(type=AgentKind.CLAUDE_CODE))
    await agent.start(str(tmp_path))

    async def failed_query(*args, **kwargs):
        yield ResultMessage(
            subtype="error_during_execution",
            duration_ms=0,
            duration_api_ms=0,
            is_error=True,
            num_turns=1,
            session_id="failed",
            usage={"input_tokens": 1, "output_tokens": 1},
            result=detail,
            api_error_status=status,
        )
        raise ProcessError("process failed", exit_code=1, stderr="")

    with patch("coder_eval.agents.claude_code_agent.query", failed_query), pytest.raises(AgentCrashError) as caught:
        await agent.communicate("explain the process")

    category = categorize_error(caught.value, {"component": "agent"})
    assert category.value == expected
    assert should_retry(category, 0) is (expected in {"agent_crash", "agent_rate_limit"})


@pytest.mark.parametrize(
    ("sdk_error", "parent", "is_error", "expected"),
    [
        ("billing_error", None, True, "agent_billing_error"),
        ("rate_limit", None, True, "agent_rate_limit"),
        ("server_error", None, True, "agent_rate_limit"),
        ("authentication_failed", None, True, "agent_auth_error"),
        ("billing_error", "child-tool", True, None),
        ("billing_error", None, False, None),
    ],
)
async def test_claude_assistant_error_metadata_only_applies_to_failed_root_turn(
    sdk_error, parent, is_error, expected, tmp_path
):
    from claude_agent_sdk import AssistantMessage, ResultMessage

    from coder_eval.errors.categorization import categorize_error

    agent = ClaudeCodeAgent(parse_agent_config(type=AgentKind.CLAUDE_CODE))
    await agent.start(str(tmp_path))

    async def messages(**kwargs):
        yield AssistantMessage(content=[], model="test", parent_tool_use_id=parent, error=sdk_error)
        yield ResultMessage(
            subtype="success",
            duration_ms=0,
            duration_api_ms=0,
            is_error=is_error,
            num_turns=1,
            session_id="session",
            result="Invoice invalid payment 402",
            api_error_status=429
            if sdk_error in {"billing_error", "server_error"} and parent is None and is_error
            else None,
        )

    with patch("coder_eval.agents.claude_code_agent.query", messages):
        if expected is not None:
            with pytest.raises(AgentCrashError) as caught:
                await agent.communicate("question")
            assert categorize_error(caught.value, {"component": "agent"}).value == expected
            assert agent.pending_turn is not None and agent.pending_turn.crashed
        else:
            turn = await agent.communicate("question")
            assert not turn.crashed


@pytest.mark.asyncio
async def test_claude_agent_session_resumption():
    """Test that session_id from first communicate() is passed as resume on subsequent calls."""
    config = parse_agent_config(
        type=AgentKind.CLAUDE_CODE,
        permission_mode="acceptEdits",
    )
    agent = ClaudeCodeAgent(config)

    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir)

        # Track options passed to query() across calls
        captured_options = []

        class ResultMessage:
            def __init__(self, session_id):
                self.session_id = session_id
                self.usage = {"input_tokens": 10, "output_tokens": 5}
                self.total_cost_usd = 0.001
                self.num_turns = 1
                self.is_error = False
                self.result = "Done"

        class AssistantMessage:
            def __init__(self):
                self.content = "I did the thing."
                self.model = "mock-model"

        async def mock_query(prompt, options):
            captured_options.append(options)
            yield AssistantMessage()
            yield ResultMessage(session_id="test-session-abc")

        with patch("coder_eval.agents.claude_code_agent.query", mock_query):
            # First call: no session_id yet
            await agent.communicate("first prompt")
            assert captured_options[0].resume is None
            assert agent._session_id == "test-session-abc"

            # Second call: should pass session_id as resume
            await agent.communicate("second prompt")
            assert captured_options[1].resume == "test-session-abc"


@pytest.mark.asyncio
async def test_claude_agent_errored_result_does_not_commit_session_id():
    """When a ResultMessage arrives with is_error=True, the agent must NOT
    commit the attached session_id. Otherwise a retry (e.g. after the CLI
    crashes mid-turn) resumes from a broken transcript and often
    reproduces the same crash — exactly the failure mode that made UIA
    smoke runs permanently red."""
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits")
    agent = ClaudeCodeAgent(config)

    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir)

        class ResultMessage:
            def __init__(self, session_id: str, is_error: bool):
                self.session_id = session_id
                self.usage = {"input_tokens": 1, "output_tokens": 1}
                self.total_cost_usd = 0.0
                self.num_turns = 1
                self.is_error = is_error
                self.result = None

        class AssistantMessage:
            def __init__(self) -> None:
                self.content = "..."
                self.model = "mock-model"

        # First: a clean turn commits session_id as usual.
        async def mock_ok(prompt, options):
            yield AssistantMessage()
            yield ResultMessage(session_id="good-session", is_error=False)

        with patch("coder_eval.agents.claude_code_agent.query", mock_ok):
            await agent.communicate("clean turn")
            assert agent._session_id == "good-session"

        # Second: an errored turn arriving with a NEW session_id must NOT
        # overwrite the previous good one, so the next retry resumes
        # from the last-known-good state (or restarts clean if no prior
        # good turn existed).
        async def mock_err(prompt, options):
            yield AssistantMessage()
            yield ResultMessage(session_id="poisoned-session", is_error=True)

        with patch("coder_eval.agents.claude_code_agent.query", mock_err):
            await agent.communicate("errored turn")
            assert agent._session_id == "good-session"


@pytest.mark.asyncio
async def test_claude_agent_session_resumption_none_degrades_gracefully():
    """When SDK returns session_id=None, agent should degrade to a fresh session."""
    config = parse_agent_config(
        type=AgentKind.CLAUDE_CODE,
        permission_mode="acceptEdits",
    )
    agent = ClaudeCodeAgent(config)

    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir)

        captured_options = []

        class ResultMessage:
            def __init__(self, session_id):
                self.session_id = session_id
                self.usage = {"input_tokens": 10, "output_tokens": 5}
                self.total_cost_usd = 0.001
                self.num_turns = 1
                self.is_error = False
                self.result = "Done"

        class AssistantMessage:
            def __init__(self):
                self.content = "I did the thing."
                self.model = "mock-model"

        async def mock_query(prompt, options):
            captured_options.append(options)
            yield AssistantMessage()
            yield ResultMessage(session_id=None)

        with patch("coder_eval.agents.claude_code_agent.query", mock_query):
            await agent.communicate("first prompt")
            assert agent._session_id is None

            # Second call: resume should be None (fresh session)
            await agent.communicate("second prompt")
            assert captured_options[1].resume is None


@pytest.mark.asyncio
async def test_claude_agent_session_rotation():
    """When SDK returns a different session_id on second call, agent should use the new one."""
    config = parse_agent_config(
        type=AgentKind.CLAUDE_CODE,
        permission_mode="acceptEdits",
    )
    agent = ClaudeCodeAgent(config)

    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir)

        captured_options = []
        call_count = 0

        class ResultMessage:
            def __init__(self, session_id):
                self.session_id = session_id
                self.usage = {"input_tokens": 10, "output_tokens": 5}
                self.total_cost_usd = 0.001
                self.num_turns = 1
                self.is_error = False
                self.result = "Done"

        class AssistantMessage:
            def __init__(self):
                self.content = "I did the thing."
                self.model = "mock-model"

        async def mock_query(prompt, options):
            nonlocal call_count
            captured_options.append(options)
            yield AssistantMessage()
            # Return different session_id on each call
            call_count += 1
            yield ResultMessage(session_id=f"session-{call_count}")

        with patch("coder_eval.agents.claude_code_agent.query", mock_query):
            await agent.communicate("first prompt")
            assert agent._session_id == "session-1"

            await agent.communicate("second prompt")
            assert captured_options[1].resume == "session-1"
            assert agent._session_id == "session-2"

            # Third call should use the rotated session_id
            await agent.communicate("third prompt")
            assert captured_options[2].resume == "session-2"


@pytest.mark.asyncio
async def test_claude_agent_session_retained_on_error():
    """On error, _session_id should retain its value from the last successful result."""
    config = parse_agent_config(
        type=AgentKind.CLAUDE_CODE,
        permission_mode="acceptEdits",
    )
    agent = ClaudeCodeAgent(config)

    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir)

        class ResultMessage:
            def __init__(self, session_id):
                self.session_id = session_id
                self.usage = {"input_tokens": 10, "output_tokens": 5}
                self.total_cost_usd = 0.001
                self.num_turns = 1
                self.is_error = False
                self.result = "Done"

        class AssistantMessage:
            def __init__(self):
                self.content = "I did the thing."
                self.model = "mock-model"

        # First call succeeds and sets session_id
        async def mock_query_ok(prompt, options):
            yield AssistantMessage()
            yield ResultMessage(session_id="good-session")

        with patch("coder_eval.agents.claude_code_agent.query", mock_query_ok):
            await agent.communicate("first prompt")
            assert agent._session_id == "good-session"

        # Second call raises an error mid-stream
        async def mock_query_error(prompt, options):
            raise RuntimeError("SDK connection lost")
            yield

        with (
            patch("coder_eval.agents.claude_code_agent.query", mock_query_error),
            pytest.raises(RuntimeError, match="SDK connection lost"),
        ):
            await agent.communicate("second prompt")

        # session_id should still be the value from the successful call
        assert agent._session_id == "good-session"


class TestResultSummaryAndFormatter:
    """The agent persists the SDK's final ResultMessage as a structured
    ``ResultSummary`` on every TurnRecord (success and error), and the error
    paths read from that single source instead of reverse-scanning messages.
    These tests anchor the helpers against the real SDK dataclass — so a
    rename of subtype / stop_reason / result trips them immediately."""

    @staticmethod
    def _make_result(**overrides):
        from claude_agent_sdk.types import ResultMessage

        defaults = {
            "subtype": "success",
            "duration_ms": 0,
            "duration_api_ms": 0,
            "is_error": False,
            "num_turns": 1,
            "session_id": "s1",
            "stop_reason": None,
            "total_cost_usd": None,
            "usage": {},
            "result": None,
            "structured_output": None,
        }
        defaults.update(overrides)
        return ResultMessage(**defaults)

    def test_summarize_returns_none_for_non_result_message(self):
        class NotAResult:
            pass

        assert ClaudeCodeAgent._summarize_result(NotAResult()) is None  # type: ignore[arg-type]

    def test_summarize_defaults_subtype_to_unknown_when_missing(self):
        """Test stand-ins (with session_id + usage but no subtype) must still
        produce a usable summary so consumers like the session-id retention
        branch can read summary.is_error uniformly."""
        from types import SimpleNamespace

        msg = SimpleNamespace(session_id="s1", usage={}, is_error=True, stop_reason=None, result=None)
        summary = ClaudeCodeAgent._summarize_result(msg)  # type: ignore[arg-type]
        assert summary is not None
        assert summary.subtype == "unknown"
        assert summary.is_error is True

    def test_summarize_captures_diagnostic_fields(self):
        msg = self._make_result(
            is_error=True,
            subtype="error_during_execution",
            stop_reason="tool_error",
            result="boom",
        )
        summary = ClaudeCodeAgent._summarize_result(msg)
        assert summary is not None
        assert summary.is_error is True
        assert summary.subtype == "error_during_execution"
        assert summary.stop_reason == "tool_error"
        assert summary.result == "boom"

    def test_format_returns_none_when_summary_is_none(self):
        assert ClaudeCodeAgent._format_error_summary(None) is None

    def test_format_returns_none_when_not_an_error(self):
        summary = ClaudeCodeAgent._summarize_result(self._make_result(is_error=False, result="ignored"))
        assert ClaudeCodeAgent._format_error_summary(summary) is None

    def test_format_prefers_result_text(self):
        summary = ClaudeCodeAgent._summarize_result(
            self._make_result(is_error=True, result="Something exploded", subtype="error_during_execution")
        )
        assert ClaudeCodeAgent._format_error_summary(summary) == "Something exploded"

    def test_format_falls_back_to_subtype_and_stop_reason(self):
        summary = ClaudeCodeAgent._summarize_result(
            self._make_result(is_error=True, subtype="error_during_execution", stop_reason="tool_error")
        )
        assert ClaudeCodeAgent._format_error_summary(summary) == (
            "Result[is_error=True]: error_during_execution / tool_error"
        )

    def test_format_omits_stop_reason_when_unset(self):
        summary = ClaudeCodeAgent._summarize_result(self._make_result(is_error=True, subtype="error_during_execution"))
        assert ClaudeCodeAgent._format_error_summary(summary) == "Result[is_error=True]: error_during_execution"


@pytest.mark.asyncio
async def test_communicate_persists_result_summary_on_turn_record():
    """End-to-end: a successful turn carries a ResultSummary on the TurnRecord,
    so downstream analysis (dashboards, post-mortem) can read SDK status without
    re-walking the message stream."""
    from claude_agent_sdk.types import ResultMessage

    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits")
    agent = ClaudeCodeAgent(config)

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir)

        class AssistantMessage:
            content = "ok"
            model = "mock-model"

        async def mock_query(prompt, options):
            yield AssistantMessage()
            yield ResultMessage(
                subtype="success",
                duration_ms=0,
                duration_api_ms=0,
                is_error=False,
                num_turns=4,
                session_id="s1",
                stop_reason="end_turn",
                total_cost_usd=0.0,
                usage={"input_tokens": 1, "output_tokens": 1},
                result="all good",
                structured_output=None,
            )

        with patch("coder_eval.agents.claude_code_agent.query", mock_query):
            turn = await agent.communicate("hello")

        assert turn.result_summary is not None
        assert turn.result_summary.is_error is False
        assert turn.result_summary.subtype == "success"
        assert turn.result_summary.stop_reason == "end_turn"
        assert turn.result_summary.result == "all good"
        # SDK-reported num_turns propagated to TurnRecord.num_turns
        assert turn.num_turns == 4


@pytest.mark.asyncio
async def test_claude_agent_crash_preserves_partial_turn_record():
    """When communicate() fails mid-turn, agent.pending_turn carries a partial
    TurnRecord populated with tool calls captured before the crash.

    This is the whole point of the pending_turn slot + on_attempt_error
    plumbing: typed criteria like skill_triggered must still be able to
    observe a Skill invocation that happened before the crash.
    """
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits")
    agent = ClaudeCodeAgent(config)

    class AssistantMessage:
        def __init__(self, blocks):
            self.content = blocks
            self.model = "mock-model"

    class ToolUseBlock:
        def __init__(self, name, tool_id, input_):
            self.name = name
            self.id = tool_id
            self.input = input_

    async def mock_query(prompt, options, transport=None):
        # Agent invokes a Skill, then the stream dies before completing.
        yield AssistantMessage([ToolUseBlock("Skill", "tool-1", {"skill": "my_skill"})])
        raise RuntimeError("subprocess exited unexpectedly")

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir)

        with (
            patch("coder_eval.agents.claude_code_agent.query", mock_query),
            pytest.raises(AgentCrashError),
        ):
            await agent.communicate("do the thing")

        # Slot is populated before the raise; not yet cleared (caller must drain).
        partial = agent.pending_turn
        assert partial is not None
        assert partial.crashed is True
        assert partial.max_turns_exhausted is False
        # No ResultMessage arrived before the crash, so num_turns is None.
        assert partial.num_turns is None
        # The Skill invocation that happened before the crash is preserved.
        assert len(partial.commands) == 1
        assert partial.commands[0].tool_name == "Skill"
        assert partial.commands[0].parameters == {"skill": "my_skill"}
        # Iteration contract: partial carries the bumped iteration number; the
        # counter is NOT rolled back until discard_pending_turn() is called.
        assert partial.iteration == 1
        assert agent._iteration == 1

        await agent.discard_pending_turn()
        assert agent.pending_turn is None
        assert agent._iteration == 0


@pytest.mark.asyncio
async def test_claude_agent_crash_partial_carries_crash_reason():
    """The agent must stamp ``crash_reason`` on the partial at construction.

    Stamping at the raise site means the model is finalised before any
    downstream consumer touches it — keeps the partial-preservation flow
    safe against a future ``frozen=True`` on TurnRecord, and removes the
    orchestrator's post-construction mutation as the primary stamping point.
    """
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits")
    agent = ClaudeCodeAgent(config)

    async def mock_query(prompt, options, transport=None):
        raise RuntimeError("CLI process failed (exit code 137): killed")
        yield  # pragma: no cover

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir)

        with (
            patch("coder_eval.agents.claude_code_agent.query", mock_query),
            pytest.raises(AgentCrashError),
        ):
            await agent.communicate("go")

        partial = agent.pending_turn
        assert partial is not None
        assert partial.crash_reason is not None
        # The crash message is truncated at 200 chars, but a short message
        # passes through verbatim.
        assert "CLI process failed (exit code 137)" in partial.crash_reason


@pytest.mark.asyncio
async def test_claude_agent_timeout_partial_carries_crash_reason():
    """TurnTimeoutError partials must carry the normalised "timed out after Ns"
    reason at construction (not via post-hoc mutation)."""
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits")
    agent = ClaudeCodeAgent(config)

    async def mock_query(prompt, options, transport=None):
        raise RuntimeError("watchdog kill")
        yield  # pragma: no cover

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir)

        with (
            patch("coder_eval.agents.claude_code_agent.query", mock_query),
            patch.object(ClaudeCodeAgent, "_timed_out", staticmethod(lambda *a, **k: True)),
            pytest.raises(TurnTimeoutError),
        ):
            await agent.communicate("go", timeout=42.0)

        partial = agent.pending_turn
        assert partial is not None
        # Normalised reason: integer-second formatting matches the
        # orchestrator's defensive fallback so report rendering is consistent.
        assert partial.crash_reason == "Agent turn timed out after 42s"


@pytest.mark.asyncio
async def test_claude_agent_repeated_crashes_keep_iteration_stable():
    """Consecutive crashes in one orchestrator iteration all carry the same iteration number.

    discard_pending_turn() rolls back _iteration after each crash (simulating
    what the orchestrator does), so repeated failures in a single logical
    orchestrator iteration all stamp the same iteration on their partial records.
    A subsequent clean call then advances the counter by one. This is what the
    orchestrator's multiple-partials-per-iteration contract relies on.
    """
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits")
    agent = ClaudeCodeAgent(config)

    class AssistantMessage:
        def __init__(self, blocks):
            self.content = blocks
            self.model = "mock-model"

    class ToolUseBlock:
        def __init__(self, name, tool_id, input_):
            self.name = name
            self.id = tool_id
            self.input = input_

    async def crashing_query(prompt, options, transport=None):
        yield AssistantMessage([ToolUseBlock("Read", "tool-crash", {"file": "x"})])
        raise RuntimeError("stream died")

    clean_finished = False

    async def clean_query(prompt, options, transport=None):
        # Match the SDK shape minimally: yield one AssistantMessage then end.
        nonlocal clean_finished
        yield AssistantMessage([ToolUseBlock("Read", "tool-clean", {"file": "y"})])
        clean_finished = True

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir)

        partials: list = []
        for _ in range(3):
            with (
                patch("coder_eval.agents.claude_code_agent.query", crashing_query),
                pytest.raises(AgentCrashError),
            ):
                await agent.communicate("go")
            partials.append(agent.pending_turn)
            # Simulate the orchestrator draining and discarding after a failed attempt.
            await agent.discard_pending_turn()
            assert agent._iteration == 0

        assert all(p is not None and p.iteration == 1 and p.crashed for p in partials)

        # The clean retry advances the counter and produces iteration=1 again,
        # so all four records for this logical orchestrator iteration share 1.
        with patch("coder_eval.agents.claude_code_agent.query", clean_query):
            turn_record = await agent.communicate("go")

        assert clean_finished
        assert turn_record.iteration == 1
        assert turn_record.crashed is False
        assert agent._iteration == 1


@pytest.mark.asyncio
async def test_claude_agent_timeout_preserves_partial_turn_record():
    """agent.pending_turn carries a partial TurnRecord with pre-kill tool calls
    after a TurnTimeoutError.

    Watchdog-killed turns are exactly where observational telemetry is
    most valuable (an agent that looped on tool calls and ran the wall
    clock out). Mirrors the AgentCrashError partial-preservation path.
    """
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits")
    agent = ClaudeCodeAgent(config)

    class AssistantMessage:
        def __init__(self, blocks):
            self.content = blocks
            self.model = "mock-model"

    class ToolUseBlock:
        def __init__(self, name, tool_id, input_):
            self.name = name
            self.id = tool_id
            self.input = input_

    async def mock_query(prompt, options, transport=None):
        # Agent invokes one tool, then the watchdog kills the subprocess,
        # which the SDK surfaces as a generic Exception.
        yield AssistantMessage([ToolUseBlock("Bash", "tool-t", {"command": "sleep 1000"})])
        raise RuntimeError("process terminated by watchdog")

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir)

        # Force the agent's timeout-detection helper to return True so the
        # raised RuntimeError is classified as a timeout. Avoids needing
        # real wall-clock waits in the test.
        with (
            patch("coder_eval.agents.claude_code_agent.query", mock_query),
            patch.object(ClaudeCodeAgent, "_timed_out", staticmethod(lambda *a, **k: True)),
            pytest.raises(TurnTimeoutError),
        ):
            await agent.communicate("start", timeout=0.01)

        partial = agent.pending_turn
        assert partial is not None
        assert partial.crashed is True
        assert len(partial.commands) == 1
        assert partial.commands[0].tool_name == "Bash"
        # Slot carries the bumped iteration; counter rolls back after discard.
        assert partial.iteration == 1
        assert agent._iteration == 1
        await agent.discard_pending_turn()
        assert agent._iteration == 0


@pytest.mark.asyncio
async def test_claude_agent_error_max_turns_is_clean_completion_not_crash():
    """SDK ``error_max_turns`` (subtype + is_error + exit 1) must not raise AgentCrashError.

    The CLI emits a ResultMessage with ``subtype="error_max_turns"`` and
    ``is_error=True``, then exits 1 — which the SDK re-raises as
    ``ProcessError``. That is a legitimate "agent ran out of turns"
    outcome, not a crash. Treating it as AGENT_CRASH would make it
    retryable (max_retries=2) and resume the same prompt that just
    burned its turn budget — pure waste. Instead the agent falls
    through to the success path so the orchestrator's existing
    ``max_turns_exhausted`` handling can stop iterating.
    """
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits")
    agent = ClaudeCodeAgent(config)

    class AssistantMessage:
        def __init__(self, blocks):
            self.content = blocks
            self.model = "mock-model"

    class TextBlock:
        def __init__(self, text):
            self.text = text

    class ResultMessage:
        # Mirror the SDK shape that the agent's _is_sdk_result_message + _summarize_result expect.
        def __init__(self):
            self.session_id = "s-1"
            self.usage = {"input_tokens": 100, "output_tokens": 50}
            self.total_cost_usd = 0.01
            self.num_turns = 11  # > max_turns=10
            self.is_error = True
            self.subtype = "error_max_turns"
            self.stop_reason = "tool_use"
            self.result = None

    async def mock_query(prompt, options, transport=None):
        yield AssistantMessage([TextBlock("working on it")])
        yield ResultMessage()
        raise ProcessError("Command failed with exit code 1", exit_code=1, stderr="")

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir)

        with patch("coder_eval.agents.claude_code_agent.query", mock_query):
            # Must NOT raise: error_max_turns is a clean completion path.
            turn_record = await agent.communicate("solve something hard")

        assert turn_record.crashed is False
        assert turn_record.max_turns_exhausted is True
        # Iteration counter advances normally on a clean turn (no rollback).
        assert agent._iteration == 1
        # The ResultMessage details are still captured for diagnostics.
        assert turn_record.result_summary is not None
        assert turn_record.result_summary.subtype == "error_max_turns"


@pytest.mark.asyncio
async def test_claude_agent_error_max_turns_clean_completion_via_exception_path():
    """Sibling of the ProcessError test: the SDK sometimes wraps the
    underlying failure as a generic ``Exception`` rather than re-raising
    ``ProcessError`` directly. ``_max_turns_short_circuit`` lives in both
    ``except`` branches; this asserts the ``except Exception`` branch
    short-circuits the same way (clean completion, no crash, no rollback).
    """
    config = parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits")
    agent = ClaudeCodeAgent(config)

    class AssistantMessage:
        def __init__(self, blocks):
            self.content = blocks
            self.model = "mock-model"

    class TextBlock:
        def __init__(self, text):
            self.text = text

    class ResultMessage:
        def __init__(self):
            self.session_id = "s-1"
            self.usage = {"input_tokens": 100, "output_tokens": 50}
            self.total_cost_usd = 0.01
            self.num_turns = 11
            self.is_error = True
            self.subtype = "error_max_turns"
            self.stop_reason = "tool_use"
            self.result = None

    async def mock_query(prompt, options, transport=None):
        yield AssistantMessage([TextBlock("working on it")])
        yield ResultMessage()
        # The SDK may wrap the underlying CLI failure as a bare Exception
        # rather than ProcessError — exercise the except-Exception branch.
        raise RuntimeError("SDK stream wrapped the CLI exit-1 as a bare Exception")

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir)

        with patch("coder_eval.agents.claude_code_agent.query", mock_query):
            turn_record = await agent.communicate("solve something hard")

        assert turn_record.crashed is False
        assert turn_record.max_turns_exhausted is True
        assert agent._iteration == 1
        assert turn_record.result_summary is not None
        assert turn_record.result_summary.subtype == "error_max_turns"


def _api_call(n, parent_tool_use_id=None):
    """One API call as the SDK streams it: one message per content block, one shared id."""
    from tests._fixtures.golden_streams.claude_fixtures import AssistantMessage, ThinkingBlock, ToolUseBlock

    mid = f"{'sub' if parent_tool_use_id else 'msg'}-{n}"
    return [
        AssistantMessage([ThinkingBlock("planning")], message_id=mid, parent_tool_use_id=parent_tool_use_id),
        AssistantMessage(
            [ToolUseBlock(f"{mid}-tool", "Bash", {"command": "echo hi"})],
            message_id=mid,
            parent_tool_use_id=parent_tool_use_id,
        ),
    ]


@pytest.mark.asyncio
async def test_claude_agent_max_turns_backstop_ends_a_turn_the_cli_did_not_cap():
    """A CLI that ignores --max-turns is cut when it begins API call max_turns + 1."""
    from tests._fixtures.golden_streams.claude_fixtures import ResultMessage

    agent = ClaudeCodeAgent(parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits"))
    pulled = 0

    passed_transport = []

    async def mock_query(prompt, options, transport=None):
        nonlocal pulled
        passed_transport.append(transport)
        for n in range(200):
            for message in _api_call(n):
                pulled += 1
                yield message
        yield ResultMessage(num_turns=200)

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir)
        with (
            patch("coder_eval.agents.claude_code_agent.query", mock_query),
            patch.object(ClaudeCodeAgent, "_kill_transport") as kill,
        ):
            turn_record = await agent.communicate("loop forever", max_turns=3)

    # No turn timeout here, so the cap alone must give the backstop a process to kill.
    assert passed_transport[0] is not None
    kill.assert_called_once_with(passed_transport[0])
    assert pulled == 3 * 2 + 1
    assert turn_record.crashed is False
    assert turn_record.max_turns_exhausted is True
    assert turn_record.num_turns == 4
    assert len(turn_record.commands) == 3


@pytest.mark.asyncio
async def test_claude_agent_cooperative_stop_kills_the_cli():
    """A cooperative stop with no timeout or cap still kills the CLI instead of leaving it running."""
    agent = ClaudeCodeAgent(parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits"))
    pulled = 0
    passed_transport = []

    async def mock_query(prompt, options, transport=None):
        nonlocal pulled
        passed_transport.append(transport)
        for n in range(200):
            for message in _api_call(n):
                pulled += 1
                yield message

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir)
        with (
            patch("coder_eval.agents.claude_code_agent.query", mock_query),
            patch.object(ClaudeCodeAgent, "_kill_transport") as kill,
        ):
            turn_record = await agent.communicate("loop forever", should_stop=lambda: pulled >= 4)

    assert passed_transport[0] is not None
    kill.assert_called_once_with(passed_transport[0])
    assert pulled == 4
    assert turn_record.crashed is False
    assert turn_record.max_turns_exhausted is False


@pytest.mark.asyncio
async def test_claude_agent_max_turns_backstop_ignores_emissions_and_subagent_calls():
    """Per-block emissions share one API call, and sub-agent calls have their own cap."""
    from tests._fixtures.golden_streams.claude_fixtures import ResultMessage

    agent = ClaudeCodeAgent(parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits"))

    async def mock_query(prompt, options, transport=None):
        for message in _api_call(0):
            yield message
        for n in range(5):
            for message in _api_call(n, parent_tool_use_id="msg-0-tool"):
                yield message
        for message in _api_call(1):
            yield message
        yield ResultMessage(num_turns=2)

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir)
        with patch("coder_eval.agents.claude_code_agent.query", mock_query):
            turn_record = await agent.communicate("delegate", max_turns=2)

    assert turn_record.max_turns_exhausted is False
    assert turn_record.num_turns == 2
    assert turn_record.result_summary is not None
    assert turn_record.result_summary.subtype == "success"


def test_setting_sources_default_is_project():
    """When config.setting_sources is None, it defaults to ['project'] at runtime."""
    config = parse_agent_config(
        type=AgentKind.CLAUDE_CODE,
        permission_mode="acceptEdits",
        setting_sources=None,  # Explicitly None
    )
    agent = ClaudeCodeAgent(config)

    # At runtime, _communicate would pass setting_sources=['project'] to ClaudeAgentOptions
    # Verify the config allows this None→['project'] fallback by checking the condition
    assert config.setting_sources is None
    assert agent.config.setting_sources is None


def test_setting_sources_explicit_empty_list():
    """When config.setting_sources is [], it should be passed as-is (for judge isolation)."""
    config = parse_agent_config(
        type=AgentKind.CLAUDE_CODE,
        permission_mode="acceptEdits",
        setting_sources=[],
    )
    agent = ClaudeCodeAgent(config)

    # Empty list is explicitly passed to isolate the agent from host settings
    assert agent.config.setting_sources == []


def test_setting_sources_custom_list():
    """When config.setting_sources is ['project', 'user'], it should be preserved."""
    config = parse_agent_config(
        type=AgentKind.CLAUDE_CODE,
        permission_mode="acceptEdits",
        setting_sources=["project", "user"],
    )
    agent = ClaudeCodeAgent(config)

    assert agent.config.setting_sources == ["project", "user"]


class TestClaudeTurnState:
    """Unit tests for the per-turn state object extracted from communicate().

    Driving its handler methods directly gives independent coverage of the
    stream-dispatch logic without standing up a full communicate() turn.
    """

    @staticmethod
    def _state(agent):
        from coder_eval.agents.claude_code_agent import _ClaudeTurnState
        from coder_eval.streaming.callbacks import CompositeStreamCallback
        from coder_eval.streaming.collector import EventCollector

        events: list = []

        class _Collect:
            def on_event(self, event):
                events.append(event)

        collector = EventCollector()
        emit = CompositeStreamCallback([collector, _Collect()])
        state = _ClaudeTurnState(
            agent,
            emit=emit,
            collector=collector,
            task_id="claude_code",
            user_input="hi",
            iteration=1,
            max_turns=None,
            log=agent._log,
            turn_start_time=time.monotonic(),
            deadline=None,
        )
        return state, events

    def test_on_assistant_message_records_command_and_emits_tool_start(self):
        from coder_eval.streaming.events import ToolStartEvent
        from tests._fixtures.golden_streams.claude_fixtures import AssistantMessage, ToolUseBlock

        agent = ClaudeCodeAgent(parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits"))
        state, events = self._state(agent)

        msg = AssistantMessage(
            [ToolUseBlock("t1", "Bash", {"command": "ls"})],
            usage={"input_tokens": 10, "output_tokens": 5},
            message_id="m1",
        )
        state.on_assistant_message(msg)

        # One AssistantMessage telemetry record captured with its per-message tokens.
        assert len(state.sdk_messages) == 1
        assert state.sdk_messages[0].input_tokens == 10
        # The tool_use block registered a pending command + emitted ToolStart.
        assert "t1" in state.pending_commands
        assert state.pending_commands["t1"]["telemetry"].tool_name == "Bash"
        tool_starts = [e for e in events if isinstance(e, ToolStartEvent)]
        assert len(tool_starts) == 1
        assert tool_starts[0].tool.tool_id == "t1"

    def test_on_user_message_resolves_pending_command(self):
        from coder_eval.streaming.events import ToolEndEvent, ToolEndStatus
        from tests._fixtures.golden_streams.claude_fixtures import AssistantMessage, ToolUseBlock, UserMessage

        agent = ClaudeCodeAgent(parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits"))
        state, events = self._state(agent)

        state.on_assistant_message(AssistantMessage([ToolUseBlock("t1", "Bash", {"command": "ls"})], message_id="m1"))
        state.on_user_message(UserMessage("t1", False, "file1.py\nfile2.py"))

        cmd = state.pending_commands["t1"]["telemetry"]
        assert cmd.result_status == "success"
        assert cmd.result_summary == "file1.py\nfile2.py"
        tool_ends = [e for e in events if isinstance(e, ToolEndEvent)]
        assert len(tool_ends) == 1
        assert tool_ends[0].status == ToolEndStatus.OK

    def _run_alias_turn(self, route: ApiRoute, config_model: str | None, *, crashed: bool = False):
        """Drive one turn whose SDK reports the alias ``claude-sonnet-5``; a crash ends it as a TIMEOUT."""
        from coder_eval.streaming.events import AgentEndStatus
        from tests._fixtures.golden_streams.claude_fixtures import AssistantMessage, TextBlock

        agent = ClaudeCodeAgent(parse_agent_config(type=AgentKind.CLAUDE_CODE), route=route)
        state, events = self._state(agent)
        state.effective_model = agent._resolve_effective_model(config_model, {}, None)

        state.on_assistant_message(AssistantMessage([TextBlock("done")], message_id="m1", model="claude-sonnet-5"))
        status = AgentEndStatus.TIMEOUT if crashed else AgentEndStatus.COMPLETED
        state.finalize(status, crashed=crashed, crash_reason="boom" if crashed else None)
        return agent, state, events

    @pytest.mark.parametrize(
        ("route", "config_model", "expected"),
        [
            pytest.param(
                BedrockRoute(region="eu-north-1"),
                "claude-sonnet-5",
                "eu.anthropic.claude-sonnet-5",
                id="bedrock-records-qualified-alias",
            ),
            pytest.param(
                BedrockRoute(region="eu-north-1"),
                None,
                "claude-sonnet-5",
                id="bedrock-without-resolved-model-falls-back-to-sdk",
            ),
            pytest.param(DirectRoute(), "sonnet", "claude-sonnet-5", id="direct-records-sdk-model"),
            pytest.param(
                LiteLLMRoute(model="zai.glm-5"), "zai.glm-5", "claude-sonnet-5", id="litellm-records-sdk-model"
            ),
        ],
    )
    def test_model_used_on_agent_end(self, route: ApiRoute, config_model: str | None, expected: str):
        from coder_eval.streaming.events import AgentEndEvent

        _, state, events = self._run_alias_turn(route, config_model)

        (end,) = [e for e in events if isinstance(e, AgentEndEvent)]
        assert end.model_used == expected
        assert state.collector.build_turn_record().model_used == expected
        assert state.sdk_messages[0].model == "claude-sonnet-5"

    def test_model_used_on_crashed_partial_turn(self):
        agent, _, _ = self._run_alias_turn(BedrockRoute(region="eu-north-1"), "claude-sonnet-5", crashed=True)

        assert agent.pending_turn is not None
        assert agent.pending_turn.model_used == "eu.anthropic.claude-sonnet-5"


class TestAgentBaseHelpers:
    """Unit tests for the shared mid-turn failure kernels on the Agent base."""

    @staticmethod
    def _agent():
        return ClaudeCodeAgent(parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits"))

    def test_finalize_and_raise_timeout(self):
        from coder_eval.errors.agent import format_timeout_reason
        from coder_eval.streaming.events import AgentEndStatus

        agent = self._agent()
        agent._iteration = 3
        calls: list = []

        def fake_finalize(status, *, crashed, crash_reason):
            # Asserting here locks the ORDER: _state must already be ERROR by the
            # time finalize runs (i.e. _state=ERROR precedes finalize precedes raise).
            assert agent._state == AgentState.ERROR
            calls.append((status, crashed, crash_reason))

        with pytest.raises(TurnTimeoutError) as exc:
            agent._finalize_and_raise_timeout(fake_finalize, 30.0)

        # _state=ERROR -> finalize(TIMEOUT, crashed=True, reason) -> raise, in order.
        assert agent._state == AgentState.ERROR
        assert calls == [(AgentEndStatus.TIMEOUT, True, format_timeout_reason(30.0))]
        assert exc.value.timeout_seconds == 30.0
        assert exc.value.iteration == 3

    def test_finalize_and_raise_crash_truncates_reason_but_raises_full(self):
        from coder_eval.errors.agent import truncate_crash_message
        from coder_eval.streaming.events import AgentEndStatus

        agent = self._agent()
        calls: list = []

        def fake_finalize(status, *, crashed, crash_reason):
            assert agent._state == AgentState.ERROR  # order: _state precedes finalize
            calls.append((status, crashed, crash_reason))

        long_message = "x" * 300
        with pytest.raises(AgentCrashError) as exc:
            agent._finalize_and_raise_crash(fake_finalize, long_message)

        assert agent._state == AgentState.ERROR
        assert calls[0][0] == AgentEndStatus.CRASHED
        assert calls[0][1] is True
        # crash_reason is truncated for storage...
        assert calls[0][2] == truncate_crash_message(long_message)
        assert len(calls[0][2]) < len(long_message)
        # ...but the raised AgentCrashError carries the message as passed.
        assert str(exc.value) == long_message

    def test_capture_partial_turn_sets_pending_from_collector(self):
        from coder_eval.streaming.collector import EventCollector

        agent = self._agent()
        agent._capture_partial_turn(EventCollector())
        assert agent.pending_turn is not None

    def test_capture_partial_turn_falls_back_to_none_on_build_error(self):
        from coder_eval.models import TurnRecord

        agent = self._agent()
        # Pre-seed a stale partial to prove it gets cleared on a build failure.
        agent.pending_turn = TurnRecord(iteration=1, user_input="p", agent_output="stale", crashed=True)

        class _BadCollector:
            def build_turn_record(self):
                raise RuntimeError("cannot build")

        agent._capture_partial_turn(_BadCollector())
        assert agent.pending_turn is None


@pytest.mark.asyncio
async def test_watchdog_callback_targets_its_own_turn_transport_across_calls():
    """A turn's watchdog on_timeout closure must capture its OWN transport
    (``watchdog_target``), never ``self._active_transport``.

    Regression guard for the Phase-2 state-object extraction: a stale turn-1
    watchdog firing after turn 2 has started (and turn 1's transport reference
    cleared from ``self._active_transport``) must still kill turn 1's subprocess
    and never touch turn 2's. This cross-turn property is invisible to the
    (single-turn, mocked) golden master.
    """
    agent = ClaudeCodeAgent(parse_agent_config(type=AgentKind.CLAUDE_CODE, permission_mode="acceptEdits"))

    captured_callbacks: list = []

    class _FakeWatchdog:
        def __init__(self, *, timeout_seconds=None, on_timeout=None, asyncio_task_to_cancel=None, label=""):
            captured_callbacks.append(on_timeout)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def _make_transport():
        transport = MagicMock()
        transport._process = MagicMock()
        transport._process.returncode = None  # still running, so kill() would fire
        return transport

    transport_a = _make_transport()
    transport_b = _make_transport()

    async def mock_query(prompt, options, transport=None):
        # Clean turn: yield nothing so communicate finalizes via COMPLETED.
        if False:  # pragma: no cover - keep this an async generator
            yield None

    with tempfile.TemporaryDirectory() as tmpdir:
        await agent.start(tmpdir)
        with (
            patch("coder_eval.agents.claude_code_agent.ThreadedWatchdog", _FakeWatchdog),
            patch(
                "coder_eval.agents.claude_code_agent.SubprocessCLITransport",
                side_effect=[transport_a, transport_b],
            ),
            patch("coder_eval.agents.claude_code_agent.query", mock_query),
        ):
            await agent.communicate("turn 1", timeout=30.0)
            await agent.communicate("turn 2", timeout=30.0)

    assert len(captured_callbacks) == 2
    # Both turns finished, so self._active_transport is None. Fire turn 1's
    # watchdog: it must kill turn 1's captured transport (not no-op on the
    # cleared instance attr) and must not touch turn 2's transport.
    captured_callbacks[0]()
    transport_a._process.kill.assert_called_once()
    transport_b._process.kill.assert_not_called()
