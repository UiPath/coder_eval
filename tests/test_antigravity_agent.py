"""Tests for the Antigravity agent backend (registration, config, token/tool mapping).

These exercise the wiring and the pure mapping helpers; they do NOT require the
optional ``google-antigravity`` SDK (all SDK use is lazy, inside ``start()``).
"""

import asyncio
import enum
import inspect
import os
import sys
from collections.abc import Callable
from datetime import datetime, timedelta
from itertools import pairwise
from types import ModuleType, SimpleNamespace
from typing import Any, get_args

import pytest

from coder_eval.agents import antigravity_agent as agent_module
from coder_eval.agents.antigravity_agent import (
    _ANTIGRAVITY_TO_CLAUDE_TOOL_MAP,
    _DEFAULT_MODEL,
    AntigravityAgent,
    _enum_value,
    _to_token_usage,
)
from coder_eval.agents.registry import AgentRegistry
from coder_eval.models import AgentKind, AntigravityAgentConfig, AssistantMessage, parse_agent_config
from coder_eval.models.agent_config import ThinkingLevel
from coder_eval.plugins import ensure_plugins_loaded
from coder_eval.pricing import calculate_cost
from tests._bracket_clock import AnchoredClock, assert_bracket_on_the_clock, assert_overhead_is_measured
from tests._fixtures.golden_streams._scrub import assert_reconciliation
from tests._fixtures.golden_streams.antigravity_fixtures import (
    _agent_with_steps,
    _FakeConversation,
    _no_sleep,
    _step,
    _tc,
    _usage,
    _UsageMeter,
)


def test_antigravity_registered_to_agent_and_config():
    """The built-in plugin hook registers antigravity → AntigravityAgent/Config."""
    ensure_plugins_loaded()
    reg = AgentRegistry.get(AgentKind.ANTIGRAVITY)
    assert reg is not None
    assert reg.agent_class is AntigravityAgent
    assert reg.config_class is AntigravityAgentConfig


def test_config_dispatch_and_thinking_default():
    """parse_agent_config routes type=antigravity to its config; thinking defaults to medium."""
    cfg = parse_agent_config(type="antigravity")
    assert isinstance(cfg, AntigravityAgentConfig)
    assert cfg.thinking_level == "medium"
    assert cfg.model is None


@pytest.mark.parametrize("level", ["minimal", "low", "medium", "high", "xhigh"])
def test_config_accepts_valid_thinking_levels(level: str):
    cfg = parse_agent_config(type="antigravity", thinking_level=level)
    assert isinstance(cfg, AntigravityAgentConfig)
    assert cfg.thinking_level == level


def test_config_rejects_invalid_thinking_level():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        parse_agent_config(type="antigravity", thinking_level="ultra")


def test_effective_model_prefers_config_then_default():
    """agent.model wins; otherwise the recommended Gemini 3 Pro default applies."""
    pinned = AntigravityAgent(parse_agent_config(type="antigravity", model="gemini-3.5-flash"))
    assert pinned._effective_model() == "gemini-3.5-flash"

    unpinned = AntigravityAgent(parse_agent_config(type="antigravity"))
    # No ANTIGRAVITY_MODEL set in the test env → falls through to the default.
    assert unpinned._effective_model() == _DEFAULT_MODEL


def test_environment_info_reports_append_prompt_semantics():
    """Antigravity always appends system_prompt (TemplatedSystemInstructions);
    the cross-agent marker in run.json records that regime."""
    agent = AntigravityAgent(parse_agent_config(type="antigravity"))

    assert agent.get_environment_info()["system_prompt_semantics"] == "append"


def _make_skill(parent, name: str) -> None:
    d = parent / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"# {name}\n")


def test_resolve_skills_paths_prefers_nested_skills_layout(tmp_path):
    """A repo-root plugin source resolves to its ``skills/`` subdir (where SKILL.md live)."""
    repo = tmp_path / "skills-repo"
    _make_skill(repo / "skills", "uipath-troubleshoot")
    agent = AntigravityAgent(parse_agent_config(type="antigravity", plugins=[{"type": "local", "path": str(repo)}]))
    assert agent._resolve_skills_paths(None) == [str((repo / "skills").resolve())]


def test_resolve_skills_paths_accepts_direct_skills_dir_via_plugin_tools_dir(tmp_path):
    """A dir that *directly* parents skill dirs resolves to itself (no nested skills/)."""
    direct = tmp_path / "node_modules" / "@uipath"
    _make_skill(direct, "uipath-agents")
    agent = AntigravityAgent(parse_agent_config(type="antigravity"))
    assert agent._resolve_skills_paths(str(direct)) == [str(direct.resolve())]


def test_resolve_skills_paths_dedupes_and_drops_unresolved(tmp_path):
    """Unresolved env-var paths are dropped; the same root from two sources appears once."""
    repo = tmp_path / "skills-repo"
    _make_skill(repo / "skills", "uipath-solution")
    agent = AntigravityAgent(
        parse_agent_config(
            type="antigravity",
            plugins=[
                {"type": "local", "path": "$DEFINITELY_UNSET_SKILLS_VAR/x"},
                {"type": "local", "path": str(repo)},
            ],
        )
    )
    # plugin_tools_dir points at the same resolved root as the plugin → deduped to one.
    assert agent._resolve_skills_paths(str(repo)) == [str((repo / "skills").resolve())]


def test_resolve_skills_paths_empty_without_sources():
    """No plugins and no plugin_tools_dir → empty list (harness default, no skills)."""
    agent = AntigravityAgent(parse_agent_config(type="antigravity"))
    assert agent._resolve_skills_paths(None) == []


def test_resolve_workspaces_includes_workdir_and_skill_roots(tmp_path):
    """workspaces = sandbox workdir + resolved skill roots. The harness confines file tools to
    ``workspaces``, and ``skills_paths`` feeds discovery only, so a skill root missing here
    is discovered and then denied on every read of its SKILL.md."""
    repo = tmp_path / "skills-repo"
    _make_skill(repo / "skills", "uipath-sdd")
    agent = AntigravityAgent(parse_agent_config(type="antigravity", plugins=[{"type": "local", "path": str(repo)}]))
    agent.working_directory = tmp_path / "work"
    skills_paths = agent._resolve_skills_paths(None)
    assert agent._resolve_workspaces(skills_paths) == [
        str(tmp_path / "work"),
        str((repo / "skills").resolve()),
    ]


def test_to_token_usage_maps_gemini_buckets():
    """Gemini UsageMetadata → coder_eval TokenUsage: uncached=prompt-cached,
    cache_read=cached, cache_creation=0, output=candidates+thoughts."""
    usage = SimpleNamespace(
        prompt_token_count=1000,
        cached_content_token_count=200,
        candidates_token_count=50,
        thoughts_token_count=30,
        total_token_count=1080,
    )
    tu = _to_token_usage(usage, model="gemini-3.1-pro-preview")
    assert tu.uncached_input_tokens == 800
    assert tu.cache_read_input_tokens == 200
    assert tu.cache_creation_input_tokens == 0
    assert tu.output_tokens == 80
    # input_tokens is the derived total of the three input buckets.
    assert tu.input_tokens == 1000
    # Cost is rate-carded (Pro: $2/M in, $12/M out, $0.20/M cached).
    expected = (800 * 2.0 + 80 * 12.0 + 200 * 0.20) / 1_000_000
    assert tu.total_cost_usd == pytest.approx(expected)


def test_to_token_usage_handles_missing_fields():
    """A bare usage object (None counters) maps to an all-zero TokenUsage."""
    tu = _to_token_usage(SimpleNamespace(), model=None)
    assert tu.is_empty()
    assert tu.total_cost_usd is None


def test_enum_value_unwraps_str_enum_and_passes_plain():
    import enum

    class S(enum.StrEnum):
        A = "VALUE_A"

    assert _enum_value(S.A) == "VALUE_A"
    assert _enum_value("plain") == "plain"


def test_tool_name_map_covers_core_builtins():
    """The Gemini builtin tools map to the canonical Claude-ish names criteria key on."""
    assert _ANTIGRAVITY_TO_CLAUDE_TOOL_MAP["run_command"] == "Bash"
    assert _ANTIGRAVITY_TO_CLAUDE_TOOL_MAP["create_file"] == "Write"
    assert _ANTIGRAVITY_TO_CLAUDE_TOOL_MAP["edit_file"] == "Edit"
    assert _ANTIGRAVITY_TO_CLAUDE_TOOL_MAP["view_file"] == "Read"


def test_both_subagent_builtins_report_as_task():
    """A criterion that counts `Task` calls sees a single subagent and a workflow of them alike."""
    assert _ANTIGRAVITY_TO_CLAUDE_TOOL_MAP["invoke_subagent"] == "Task"
    assert _ANTIGRAVITY_TO_CLAUDE_TOOL_MAP["run_workflow"] == "Task"


def test_every_web_builtin_reports_as_a_web_tool():
    """A run audited for web use finds both web builtins under their canonical names."""
    assert _ANTIGRAVITY_TO_CLAUDE_TOOL_MAP["search_web"] == "WebSearch"
    assert _ANTIGRAVITY_TO_CLAUDE_TOOL_MAP["read_url_content"] == "WebFetch"


@pytest.mark.parametrize(
    "model",
    [
        agent_module._DEFAULT_MODEL,
        "gemini-4-carbon",
        "gemini-4-argon",
        "gemini-4-neon",
        "gemini-4-hydrogen",
        "gemini-3.1-pro-preview",
        "gemini-3.1-pro-preview-customtools",
        "gemini-3-pro-preview",
        "gemini-3.8-flash",
        "gemini-3.7-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-3.1-flash-lite-preview",
        "gemini-3-flash-preview",
    ],
)
def test_gemini_models_are_priced(model: str):
    """Every Gemini model the backend may run has a rate-card entry (cost is not None)."""
    cost = calculate_cost(model, 1000, 1000, 0, 0)
    assert cost is not None and cost > 0


# --- communicate() step-stream mapping (SDK mocked via fake Step stream) ---------


class _FiringWatchdog:
    """Fake ThreadedWatchdog that fires ``on_timeout`` synchronously at entry.

    Sets ``state.timeout_hit = True`` before any draining happens (exactly
    like the real watchdog thread firing early), so a CancelledError raised
    later — whether from the first drain or from a poll loop's re-drain — is
    classified via the SAME existing ``if state.timeout_hit`` branch.
    """

    def __init__(self, *, on_timeout, **_kwargs):
        self._on_timeout = on_timeout

    def __enter__(self):
        self._on_timeout()
        return self

    def __exit__(self, *_exc):
        return False


async def test_communicate_maps_steps_to_turn_record():
    """A realistic think→edit→run→respond stream yields mapped commands, summed
    tokens, and the final assistant text — exercising the full mapping path."""
    steps = [
        _step("THINKING", "DONE", thinking="planning", usage=_usage(1000, 0, 10, 20)),
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("edit_file", "t1", {"file_path": "hello.py"})],
            content="Create hello.py",
        ),
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("edit_file", "t1", {"file_path": "hello.py", "diff_block": "+print('hi')"})],
        ),
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "t2", {"command_line": "python hello.py"})],
        ),
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[
                _tc("run_command", "t2", {"command_line": "python hello.py", "exit_code": 0, "combined_output": "hi"})
            ],
            usage=_usage(1200, 0, 15, 5),
        ),
        _step(
            "TEXT_RESPONSE",
            "DONE",
            content="All done.",
            content_delta="All done.",
            complete=True,
            usage=_usage(1300, 0, 30, 0),
        ),
    ]
    agent = _agent_with_steps(steps)
    tr = await agent.communicate("make hello.py")

    assert tr.crashed is False
    assert tr.agent_output == "All done."
    names = [c.tool_name for c in tr.commands]
    assert names == ["Edit", "Bash"]  # mapped + ordered by sequence
    # The run_command result (exit_code 0) is recorded as success.
    bash = next(c for c in tr.commands if c.tool_name == "Bash")
    assert bash.result_status == "success"
    # Bash params are canonicalized: command_line -> command, and the harness
    # result payload (exit_code / combined_output) is stripped, not leaked.
    assert bash.parameters == {"command": "python hello.py"}
    edit = next(c for c in tr.commands if c.tool_name == "Edit")
    assert "diff_block" not in edit.parameters  # DONE-only result field dropped
    assert edit.parameters.get("file_path") == "hello.py"
    assert tr.token_usage is not None
    # output = Σ(candidates+thoughts) over the three usage-bearing generations.
    assert tr.token_usage.output_tokens == (10 + 20) + (15 + 5) + (30 + 0)
    assert tr.token_usage.uncached_input_tokens == 1000 + 1200 + 1300
    assert tr.assistant_turn_count == 3
    # Reconciliation invariant (CLAUDE.md): summing the four per-message token
    # buckets across TurnRecord.messages (assistant + reconciliation) equals the
    # turn-level token_usage exactly — the source of truth the evalboard SUMs.
    bucketed = [m for m in tr.messages if hasattr(m, "cache_creation_tokens")]
    assert bucketed, "expected at least one bucketed (assistant/reconciliation) message"
    assert sum(m.input_tokens for m in bucketed) == tr.token_usage.uncached_input_tokens
    assert sum(m.output_tokens for m in bucketed) == tr.token_usage.output_tokens
    assert sum(m.cache_creation_tokens for m in bucketed) == tr.token_usage.cache_creation_input_tokens
    assert sum(m.cache_read_tokens for m in bucketed) == tr.token_usage.cache_read_input_tokens
    # Every generation carries its own identity. Filter explicitly: `tr.messages`
    # is list[TranscriptMessage] and ReconciliationMessage has no `message_id`,
    # so a bare comprehension would raise the moment a residual is booked.
    # The literal strings pin the 0-based Codex-parity scheme, which mere
    # distinctness (a uuid would pass) does not.
    ids = [m.message_id for m in tr.messages if isinstance(m, AssistantMessage)]
    assert ids == ["antigravity-1-msg-0", "antigravity-1-msg-1", "antigravity-1-msg-2"]
    assert agent.pending_turn is None  # success path leaves no partial


async def test_usage_comes_from_the_conversation_not_the_step():
    """SDK 0.1.18 stopped filling ``Step.usage_metadata``; reading it booked every turn at zero tokens."""
    step = _step("TEXT_RESPONSE", "DONE", content="done", complete=True)
    step.usage_metadata = _usage(999, 0, 99, 0)
    agent = _agent_with_steps([step])

    tr = await agent.communicate("go")

    assert tr.token_usage is None


async def test_usage_billed_after_the_last_step_is_still_booked():
    """The conversation may bill a call after its last Step; finalize books the remainder."""

    class _BillsAfterTheLastStep(_FakeConversation):
        async def receive_steps(self):
            async for step in super().receive_steps():
                yield step
            self.meter.feed(SimpleNamespace(billed=_usage(40, 0, 7, 0)))

    steps = [
        _step("THINKING", "DONE", thinking="plan", usage=_usage(100, 0, 5, 5)),
        _step("TEXT_RESPONSE", "DONE", content="done", content_delta="done", complete=True, step_index=1),
    ]
    agent = _agent_with_steps([])
    agent._sdk_agent = SimpleNamespace(conversation=_BillsAfterTheLastStep(steps), is_started=True)

    tr = await agent.communicate("go")

    assert tr.token_usage.uncached_input_tokens == 100 + 40
    assert tr.token_usage.output_tokens == (5 + 5) + 7
    assert tr.num_turns == 2
    bucketed = [m for m in tr.messages if hasattr(m, "cache_creation_tokens")]
    assert sum(m.input_tokens for m in bucketed) == tr.token_usage.uncached_input_tokens
    assert sum(m.output_tokens for m in bucketed) == tr.token_usage.output_tokens


async def test_communicate_normalizes_arg_keys_and_strips_done_only_results():
    """LS directory_path -> path, and tool-specific result fields that first
    appear at DONE (LS ``results``, WebSearch ``summary``) are stripped from
    parameters — so skill_triggered can't false-positive on a leaked result."""
    steps = [
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("list_directory", "t1", {"directory_path": "/work"})],
        ),
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[
                _tc("list_directory", "t1", {"directory_path": "/work", "results": "skills/uipath-agents/SKILL.md"})
            ],
        ),
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("search_web", "t2", {"query": "uipath", "summary": "skills/uipath-agents/ mention"})],
        ),
        _step("TEXT_RESPONSE", "DONE", content="done", complete=True, usage=_usage(10, 0, 1, 0)),
    ]
    tr = await _agent_with_steps(steps).communicate("x")
    ls = next(c for c in tr.commands if c.tool_name == "LS")
    assert ls.parameters == {"path": "/work"}  # renamed, results stripped
    web = next(c for c in tr.commands if c.tool_name == "WebSearch")
    assert web.parameters == {"query": "uipath"}  # summary (result) stripped
    # The leaked-result needle must NOT survive into any parameter value.
    assert all("skills/uipath-agents/" not in str(v) for c in tr.commands for v in c.parameters.values())


async def test_communicate_records_tool_error_from_nonzero_exit():
    steps = [
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "t1", {"command_line": "false", "exit_code": 1, "combined_output": "boom"})],
            usage=_usage(500, 0, 5, 0),
        ),
        _step("TEXT_RESPONSE", "DONE", content="done", complete=True, usage=_usage(510, 0, 3, 0)),
    ]
    tr = await _agent_with_steps(steps).communicate("run it")
    bash = next(c for c in tr.commands if c.tool_name == "Bash")
    assert bash.result_status == "error"


async def test_communicate_crash_sets_pending_partial_turn():
    """A mid-stream SDK error raises AgentCrashError and leaves a crashed partial."""
    from coder_eval.errors import AgentCrashError

    class _Boom:
        last_response = ""
        total_usage = _usage(0, 0, 0, 0)

        async def send(self, prompt, **kwargs):
            return None

        async def receive_steps(self):
            raise RuntimeError("kaboom")
            yield  # pragma: no cover - makes this an async generator

    from pathlib import Path

    agent = AntigravityAgent(parse_agent_config(type="antigravity"))
    agent.working_directory = Path("/tmp")
    agent._sdk_agent = SimpleNamespace(conversation=_Boom(), is_started=True)

    with pytest.raises(AgentCrashError):
        await agent.communicate("x")
    assert agent.pending_turn is not None
    assert agent.pending_turn.crashed is True

    await agent.discard_pending_turn()
    assert agent.pending_turn is None


async def test_communicate_timeout_sets_pending_partial_turn(monkeypatch):
    """A turn timeout raises TurnTimeoutError and leaves a crashed partial turn.

    Drives the timeout branch deterministically: a fake watchdog fires its
    ``on_timeout`` callback synchronously on entry (setting ``state.timeout_hit``,
    exactly what the real watchdog thread does), and the step pump then surfaces
    the cancel as ``asyncio.CancelledError`` — the :402-404 timeout branch.
    """
    import asyncio

    from coder_eval.errors import TurnTimeoutError

    monkeypatch.setattr("coder_eval.agents.antigravity_agent.ThreadedWatchdog", _FiringWatchdog)

    class _Cancelled:
        last_response = ""
        total_usage = _usage(0, 0, 0, 0)

        async def send(self, prompt, **kwargs):
            return None

        async def receive_steps(self):
            raise asyncio.CancelledError
            yield  # pragma: no cover - makes this an async generator

    from pathlib import Path

    agent = AntigravityAgent(parse_agent_config(type="antigravity"))
    agent.working_directory = Path("/tmp")
    agent._sdk_agent = SimpleNamespace(conversation=_Cancelled(), is_started=True)

    with pytest.raises(TurnTimeoutError):
        await agent.communicate("x", timeout=30.0)
    assert agent.pending_turn is not None
    assert agent.pending_turn.crashed is True

    await agent.discard_pending_turn()
    assert agent.pending_turn is None


async def test_communicate_requires_started_agent():
    agent = AntigravityAgent(parse_agent_config(type="antigravity"))
    with pytest.raises(RuntimeError, match="not started"):
        await agent.communicate("x")


class _FakeBuiltinTools(enum.StrEnum):
    """The SDK's ``types.BuiltinTools`` values, for the stubbed SDK."""

    LIST_DIR = "list_directory"
    SEARCH_DIR = "search_directory"
    FIND_FILE = "find_file"
    VIEW_FILE = "view_file"
    CREATE_FILE = "create_file"
    EDIT_FILE = "edit_file"
    RUN_COMMAND = "run_command"
    ASK_QUESTION = "ask_question"
    INVOKE_SUBAGENT = "invoke_subagent"
    RUN_WORKFLOW = "run_workflow"
    GENERATE_IMAGE = "generate_image"
    SEARCH_WEB = "search_web"
    READ_URL_CONTENT = "read_url_content"
    SCHEDULE = "schedule"
    FINISH = "finish"

    @classmethod
    def default(cls) -> list["_FakeBuiltinTools"]:
        off = {cls.ASK_QUESTION, cls.LIST_DIR, cls.SEARCH_DIR, cls.FIND_FILE}
        return [t for t in cls if t not in off]


def _install_fake_sdk(monkeypatch, sdk_agent_cls) -> None:
    """Stub ``google.antigravity`` in sys.modules so ``start()`` runs without the extra.

    ``LocalAgentConfig`` becomes a SimpleNamespace factory, so a test can assert on
    exactly the kwargs the agent built (``env``, ``policies``, ``capabilities``, ...).
    """
    ag = ModuleType("google.antigravity")
    ag.Agent = sdk_agent_cls
    ag.LocalAgentConfig = lambda **kwargs: SimpleNamespace(models=[], **kwargs)
    ag.types = SimpleNamespace(
        ThinkingLevel=lambda level: level,
        GeminiAPIEndpoint=type("GeminiAPIEndpoint", (), {}),
        GeminiModelOptions=SimpleNamespace,
        BuiltinTools=_FakeBuiltinTools,
        CapabilitiesConfig=SimpleNamespace,
    )
    hooks = ModuleType("google.antigravity.hooks")
    hooks.policy = SimpleNamespace(
        allow_all=lambda: SimpleNamespace(kind="allow_all"),
        deny=lambda tool, **kw: SimpleNamespace(kind="deny", tool=tool),
        allow=lambda tool, **kw: SimpleNamespace(kind="allow", tool=tool),
    )
    google_pkg = sys.modules.get("google") or ModuleType("google")
    monkeypatch.setitem(sys.modules, "google", google_pkg)
    monkeypatch.setitem(sys.modules, "google.antigravity", ag)
    monkeypatch.setitem(sys.modules, "google.antigravity.hooks", hooks)


# --- background-task poll loop (wait_for_wakeup is a dead stub on the Local ------
# harness; see antigravity_agent.py's communicate() comment + the plan for the
# full evidence trail. The model leaves a tool call open (never DONE) when it
# backgrounds work and goes idle -- these tests drive that signal directly. ------


def test_has_orphaned_tool_call_detects_active_vs_other_statuses():
    """Allowlist on ACTIVE, not a denylist on "not closed": a tool stuck in
    WAITING_FOR_USER/CANCELED/UNKNOWN is also never added to _closed_tools
    (that set only tracks DONE/ERROR), but must NOT be treated as pollable —
    it will never become DONE on its own (Phase-2-review finding). Layered on
    top: a cid already in _closed_tools is never orphaned even if its last-seen
    status were ever left at ACTIVE by a re-emission (final-review finding)."""
    from coder_eval.agents.antigravity_agent import _AntigravityTurnState

    state = _AntigravityTurnState.__new__(_AntigravityTurnState)
    state._closed_tools = set()
    state._tool_last_status = {}
    state._tool_raw_names = {"t1": "run_command", "t2": "run_command"}
    assert state.has_orphaned_tool_call() is False  # no tool calls at all

    state._tool_last_status = {"t1": "ACTIVE"}
    assert state.has_orphaned_tool_call() is True  # genuinely still running

    state._tool_last_status = {"t1": "DONE"}
    assert state.has_orphaned_tool_call() is False  # closed normally

    for stuck_status in ["WAITING_FOR_USER", "CANCELED", "UNKNOWN"]:
        state._tool_last_status = {"t1": stuck_status}
        assert state.has_orphaned_tool_call() is False, (
            f"a tool stuck in {stuck_status} must not trigger polling -- it will never become DONE"
        )

    # A second tool call still ACTIVE is enough, even if the first is DONE.
    state._tool_last_status = {"t1": "DONE", "t2": "ACTIVE"}
    assert state.has_orphaned_tool_call() is True

    # A closed cid stuck at ACTIVE (e.g. a stale re-emission) must not re-arm the
    # poll loop -- closure is authoritative over the last-seen status.
    state._closed_tools = {"t1"}
    state._tool_last_status = {"t1": "ACTIVE"}
    assert state.has_orphaned_tool_call() is False

    # Only a run_command can be backgrounded: any other tool left ACTIVE never
    # resolves on its own, so it must not arm the poll loop.
    state._closed_tools = set()
    for tool in ["edit_file", "view_file", "invoke_subagent"]:
        state._tool_raw_names = {"t1": tool}
        state._tool_last_status = {"t1": "ACTIVE"}
        assert state.has_orphaned_tool_call() is False, f"an ACTIVE {tool} must not trigger polling"


async def test_communicate_fast_path_when_no_orphaned_tools(monkeypatch):
    """A normal turn closes its tool call before the stream exhausts -- the poll
    loop's condition is False on first check, so it's never entered: exactly one
    receive_steps() call, no sleep, byte-identical to today's behavior."""
    from coder_eval.agents import antigravity_agent

    async def _sleep_should_not_be_called(_seconds: float) -> None:
        raise AssertionError("asyncio.sleep must not be called on the no-orphan fast path")

    monkeypatch.setattr(antigravity_agent.asyncio, "sleep", _sleep_should_not_be_called)

    steps = [
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "t1", {"command_line": "echo hi", "exit_code": 0, "combined_output": "hi"})],
        ),
        _step("TEXT_RESPONSE", "DONE", content="done", complete=True, usage=_usage(10, 0, 1, 0)),
    ]
    agent = _agent_with_steps(steps)
    tr = await agent.communicate("run it")

    conv = agent._sdk_agent.conversation
    assert conv.receive_steps_call_count == 1
    assert tr.agent_output == "done"


async def test_communicate_does_not_poll_a_tool_stuck_waiting_for_user(monkeypatch):
    """A tool call whose LAST status is WAITING_FOR_USER (not ACTIVE) is never
    added to _closed_tools (that set only tracks DONE/ERROR) -- but it must
    NOT be mistaken for a genuine backgrounded job either, since a headless
    eval run will never actually answer the question. This is the exact gap a
    final cross-cutting review found: has_orphaned_tool_call must allowlist
    ACTIVE specifically, not just check "not yet closed"."""
    from coder_eval.agents import antigravity_agent

    async def _sleep_should_not_be_called(_seconds: float) -> None:
        raise AssertionError("asyncio.sleep must not be called for a tool stuck WAITING_FOR_USER")

    monkeypatch.setattr(antigravity_agent.asyncio, "sleep", _sleep_should_not_be_called)

    steps = [
        _step(
            "TOOL_CALL",
            "WAITING_FOR_USER",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("ask_question", "t1", {"question": "which region?"})],
        ),
        _step("TEXT_RESPONSE", "DONE", content="waiting on you", complete=True, usage=_usage(10, 0, 1, 0)),
    ]
    agent = _agent_with_steps(steps)
    tr = await agent.communicate("do it")

    conv = agent._sdk_agent.conversation
    assert conv.receive_steps_call_count == 1  # poll loop never entered
    ask = next(c for c in tr.commands if c.tool_name == "AskUser")
    assert ask.result_status == "unknown"  # force-closed as UNRESOLVED by finalize(), not polled forever


async def test_communicate_polls_and_resumes_after_orphaned_tool_closes(monkeypatch):
    """The model backgrounds a run_command and goes idle -- the tool call stays
    ACTIVE (never DONE) even past the final TEXT_RESPONSE. The orphaned-tool
    signal triggers a poll; the second receive_steps() call closes the tool and
    delivers the real result."""
    from coder_eval.agents import antigravity_agent

    sleep_calls: list[float] = []

    async def _record_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    monkeypatch.setattr(antigravity_agent.asyncio, "sleep", _record_sleep)

    batch1 = [
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "bg1", {"command_line": "sleep 12 && echo done"})],
        ),
        _step(
            "TEXT_RESPONSE",
            "DONE",
            content="I've started this in the background.",
            content_delta="I've started this in the background.",
            complete=True,
            usage=_usage(100, 0, 10, 0),
        ),
    ]
    batch2 = [
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[
                _tc(
                    "run_command",
                    "bg1",
                    {"command_line": "sleep 12 && echo done", "exit_code": 0, "combined_output": "done"},
                )
            ],
            usage=_usage(50, 0, 5, 0),
        ),
        _step(
            "TEXT_RESPONSE",
            "DONE",
            content="All finished.",
            content_delta="All finished.",
            complete=True,
            usage=_usage(60, 0, 8, 0),
        ),
    ]
    agent = _agent_with_steps([batch1, batch2])
    tr = await agent.communicate("do it")

    assert sleep_calls == [antigravity_agent._BACKGROUND_POLL_INTERVAL_SECONDS]
    bash = next(c for c in tr.commands if c.tool_name == "Bash")
    assert bash.result_status == "success"
    assert "All finished." in tr.agent_output
    assert agent._sdk_agent.conversation.receive_steps_call_count == 2


async def test_communicate_resolves_backgrounded_tool_call_with_no_id(monkeypatch):
    """The SDK types ToolCall.id as optional; the fallback synthetic id must be
    stable across a step's own ACTIVE -> DONE re-emission (same step_index), not
    derived from a mutable counter -- otherwise the DONE step mints a fresh id
    and the ACTIVE entry is orphaned forever, stalling the poll loop for its
    full budget on every id-less turn (final-review finding)."""
    from coder_eval.agents import antigravity_agent

    monkeypatch.setattr(antigravity_agent.asyncio, "sleep", _no_sleep)

    batch1 = [
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", None, {"command_line": "sleep 12 && echo done"})],
        ),
        _step("TEXT_RESPONSE", "DONE", content="started", complete=True, usage=_usage(10, 0, 1, 0)),
    ]
    batch2 = [
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[
                _tc(
                    "run_command",
                    None,
                    {"command_line": "sleep 12 && echo done", "exit_code": 0, "combined_output": "done"},
                )
            ],
        ),
        _step("TEXT_RESPONSE", "DONE", content="All finished.", complete=True, usage=_usage(5, 0, 1, 0)),
    ]
    agent = _agent_with_steps([batch1, batch2])
    tr = await agent.communicate("do it")

    assert agent._sdk_agent.conversation.receive_steps_call_count == 2  # closed on the first poll, not the cap
    bash = next(c for c in tr.commands if c.tool_name == "Bash")
    assert bash.result_status == "success"
    assert len(tr.commands) == 1  # the id-less ACTIVE and DONE steps collapsed to ONE tool call, not two


async def test_id_less_tool_calls_in_different_trajectories_do_not_collide():
    """step_index is only unique WITHIN a trajectory -- the SDK itself keys step
    tracking on (trajectory_id, step_index), since a sub-agent trajectory can
    reuse the same low step_index values as the main one. Two id-less tool
    calls sharing a step_index but in DIFFERENT trajectories must still mint
    distinct fallback cids and produce two separate commands, not collapse
    into one (round-3 review finding); same trajectory + same step_index
    still collapses to one, as test_communicate_resolves_backgrounded_tool_call_with_no_id covers."""
    steps = [
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", None, {"command_line": "main job", "exit_code": 0, "output": "main"})],
            step_index=1,
            trajectory_id="",
        ),
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", None, {"command_line": "subagent job", "exit_code": 0, "output": "sub"})],
            step_index=1,  # same index as the step above, different trajectory
            trajectory_id="subagent-42",
        ),
        _step("TEXT_RESPONSE", "DONE", content="done", complete=True, usage=_usage(10, 0, 1, 0)),
    ]
    agent = _agent_with_steps(steps)
    tr = await agent.communicate("do two things")

    bash_calls = [c for c in tr.commands if c.tool_name == "Bash"]
    assert len(bash_calls) == 2  # distinct cids, not collapsed into one
    assert {c.tool_id for c in bash_calls} == {"run_command_1_0", "run_command_subagent-42:1_0"}


async def test_communicate_handles_two_sequential_background_jobs(monkeypatch):
    """paratransit-routing's real observed shape: the model backgrounds a job,
    it resolves, and the model immediately backgrounds a SECOND job before
    finally finishing -- the loop must not stop after just one poll cycle."""
    from coder_eval.agents import antigravity_agent

    sleep_calls: list[float] = []

    async def _record_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    monkeypatch.setattr(antigravity_agent.asyncio, "sleep", _record_sleep)

    batch1 = [
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "bgA", {"command_line": "job_a"})],
        ),
        _step("TEXT_RESPONSE", "DONE", content="started A", complete=True, usage=_usage(10, 0, 1, 0)),
    ]
    batch2 = [
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[
                _tc("run_command", "bgA", {"command_line": "job_a", "exit_code": 0, "combined_output": "a done"})
            ],
        ),
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "bgB", {"command_line": "job_b"})],
        ),
        _step("TEXT_RESPONSE", "DONE", content="started B", complete=True, usage=_usage(10, 0, 1, 0)),
    ]
    batch3 = [
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[
                _tc("run_command", "bgB", {"command_line": "job_b", "exit_code": 0, "combined_output": "b done"})
            ],
        ),
        _step("TEXT_RESPONSE", "DONE", content="all done", complete=True, usage=_usage(10, 0, 1, 0)),
    ]
    agent = _agent_with_steps([batch1, batch2, batch3])
    tr = await agent.communicate("do two things")

    assert len(sleep_calls) == 2  # exactly two poll cycles, one per backgrounded job
    bash_calls = [c for c in tr.commands if c.tool_name == "Bash"]
    assert len(bash_calls) == 2
    assert all(c.result_status == "success" for c in bash_calls)
    assert agent._sdk_agent.conversation.receive_steps_call_count == 3


async def test_communicate_stops_polling_at_max_poll_cap(monkeypatch):
    """A pathological, never-closing background job must not poll forever --
    the hard _MAX_BACKGROUND_POLLS cap bounds it independent of the turn budget."""
    from coder_eval.agents import antigravity_agent

    monkeypatch.setattr(antigravity_agent, "_MAX_BACKGROUND_POLLS", 3)
    sleep_calls: list[float] = []

    async def _record_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    monkeypatch.setattr(antigravity_agent.asyncio, "sleep", _record_sleep)

    never_closing = [
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "stuck", {"command_line": "sleep 999999"})],
        ),
        _step("TEXT_RESPONSE", "DONE", content="waiting...", complete=True, usage=_usage(10, 0, 1, 0)),
    ]
    # A single batch that opens the orphan; every later call exhausts to an
    # empty batch (see _FakeConversation's docstring, matching the real SDK) --
    # the orphan is never closed, simulating a job whose state never changes.
    agent = _agent_with_steps([never_closing])
    tr = await agent.communicate("do it forever")

    assert len(sleep_calls) == 3  # exactly _MAX_BACKGROUND_POLLS, not infinite
    bash = next(c for c in tr.commands if c.tool_name == "Bash")
    assert bash.result_status == "unknown"  # force-closed as UNRESOLVED by finalize()


async def test_communicate_poll_cap_does_not_cut_short_a_job_inside_the_deadline(monkeypatch):
    """With a turn_timeout the deadline alone bounds the wait: a solver still running
    past _MAX_BACKGROUND_POLLS cycles is waited on until it finishes. Seen live: a MIP
    solve that passed at 1211s was force-closed at the 10-minute cap."""
    from coder_eval.agents import antigravity_agent

    monkeypatch.setattr(antigravity_agent, "_MAX_BACKGROUND_POLLS", 3)
    sleep_calls: list[float] = []

    async def _record_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    monkeypatch.setattr(antigravity_agent.asyncio, "sleep", _record_sleep)

    started = [
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "solve", {"command_line": "python solve.py"})],
        ),
        _step("TEXT_RESPONSE", "DONE", content="solver running", complete=True, usage=_usage(10, 0, 1, 0)),
    ]
    finished = [
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[
                _tc(
                    "run_command", "solve", {"command_line": "python solve.py", "exit_code": 0, "combined_output": "ok"}
                )
            ],
        ),
        _step("TEXT_RESPONSE", "DONE", content="solved", complete=True, usage=_usage(10, 0, 1, 0)),
    ]
    agent = _agent_with_steps([started, [], [], [], [], finished])
    tr = await agent.communicate("solve it", timeout=1800.0)

    assert len(sleep_calls) == 5
    bash = next(c for c in tr.commands if c.tool_name == "Bash")
    assert bash.result_status == "success"


async def test_communicate_does_not_poll_a_non_command_tool_left_active(monkeypatch):
    """Only a run_command can be backgrounded. An edit_file left ACTIVE (seen live:
    an edit of a skill script on the read-only /work/plugins mount) never resolves,
    so the turn finalizes at once instead of waiting out the poll budget."""
    from coder_eval.agents import antigravity_agent

    async def _sleep_should_not_be_called(_seconds: float) -> None:
        raise AssertionError("asyncio.sleep must not be called for a non-command tool left ACTIVE")

    monkeypatch.setattr(antigravity_agent.asyncio, "sleep", _sleep_should_not_be_called)

    steps = [
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("edit_file", "e1", {"file_path": "/work/plugins/0/skills/s/scripts/x.py"})],
        ),
        _step("TEXT_RESPONSE", "DONE", content="done", complete=True, usage=_usage(10, 0, 1, 0)),
    ]
    agent = _agent_with_steps(steps)
    tr = await agent.communicate("fix it", timeout=1800.0)

    assert agent._sdk_agent.conversation.receive_steps_call_count == 1  # poll loop never entered
    edit = next(c for c in tr.commands if c.tool_name == "Edit")
    assert edit.result_status == "unknown"  # force-closed as UNRESOLVED by finalize()
    assert tr.agent_output == "done"


async def test_communicate_finalizes_gracefully_under_a_realistic_turn_timeout(monkeypatch):
    """A never-resolving orphan under a realistic 300s timeout finalizes gracefully.

    Pins: the poll deadline is a FRACTION of the configured `timeout` (300s is
    experiments/default.yaml's own turn_timeout), so the poll loop force-closes
    the orphan and grades normally before the ThreadedWatchdog cuts the turn.

    Rationale: .claude/notes/agents.md § Antigravity Step interleaving and the background poll
    """
    from coder_eval.agents import antigravity_agent

    monkeypatch.setattr(antigravity_agent.asyncio, "sleep", _no_sleep)

    # Fake clock: turn_start_time=0.0, then +130s per subsequent call. The poll
    # loop reads time.monotonic() at least twice per iteration (the while-head
    # check, then the post-sleep deadline check), so this crosses the 240s
    # deadline (0.8 * 300s) after exactly one poll cycle -- proving the exit is
    # driven by the deadline, not by exhausting all 120 cycles.
    clock = iter([0.0, 130.0, 260.0])
    monkeypatch.setattr(antigravity_agent.time, "monotonic", lambda: next(clock, 1_000_000.0))

    never_closing = [
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "stuck", {"command_line": "sleep 999999"})],
        ),
        _step("TEXT_RESPONSE", "DONE", content="waiting...", complete=True, usage=_usage(10, 0, 1, 0)),
    ]
    agent = _agent_with_steps([never_closing])

    tr = await agent.communicate("do it forever", timeout=300.0)  # the real default turn_timeout

    # Finalized and graded -- no TurnTimeoutError, no crash.
    assert tr is not None
    assert not tr.crashed
    bash = next(c for c in tr.commands if c.tool_name == "Bash")
    assert bash.result_status == "unknown"  # force-closed as UNRESOLVED by finalize()
    # Exited via the poll_deadline (well under the 120-cycle cap), matching a
    # real turn where the watchdog's 300s cutoff never gets the chance to fire.
    assert agent._sdk_agent.conversation.receive_steps_call_count < 5


class _WatchdogFiresLater:
    """Fake ThreadedWatchdog that does NOT fire on entry (unlike _FiringWatchdog
    above) -- it hands its ``on_timeout`` callback to the caller so the test can
    invoke it mid-poll-loop, simulating a real watchdog thread firing between
    poll cycles rather than before the turn even starts."""

    captured_on_timeout: Callable[[], None] | None = None

    def __init__(self, *, on_timeout, **_kwargs):
        _WatchdogFiresLater.captured_on_timeout = on_timeout

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


async def test_communicate_poll_loop_exits_promptly_once_watchdog_flag_lands(monkeypatch):
    """A watchdog timeout landing BETWEEN poll cycles (state.timeout_hit flips
    to True while the loop is sleeping) must stop the loop on its next condition
    check, not burn through the rest of _MAX_BACKGROUND_POLLS waiting for a
    cancellation that may not land on this coroutine right away (final-review
    finding: the loop condition must read the flag the watchdog already set)."""
    from coder_eval.agents import antigravity_agent

    monkeypatch.setattr(antigravity_agent, "_MAX_BACKGROUND_POLLS", 50)
    monkeypatch.setattr("coder_eval.agents.antigravity_agent.ThreadedWatchdog", _WatchdogFiresLater)

    sleep_calls: list[float] = []

    async def _fire_watchdog_on_second_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)
        if len(sleep_calls) == 2:
            assert _WatchdogFiresLater.captured_on_timeout is not None
            _WatchdogFiresLater.captured_on_timeout()

    monkeypatch.setattr(antigravity_agent.asyncio, "sleep", _fire_watchdog_on_second_sleep)

    never_closing = [
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "stuck", {"command_line": "sleep 999999"})],
        ),
        _step("TEXT_RESPONSE", "DONE", content="waiting...", complete=True, usage=_usage(10, 0, 1, 0)),
    ]
    from coder_eval.errors import TurnTimeoutError

    agent = _agent_with_steps([never_closing])
    with pytest.raises(TurnTimeoutError):
        await agent.communicate("do it forever", timeout=30.0)

    # Stopped right after the sleep that flipped timeout_hit -- NOT the (patched) cap of 50.
    assert len(sleep_calls) == 2
    # 1 initial drain + 1 poll re-drain (after sleep #1) -- the mid-loop
    # `if state.timeout_hit: break` skips the re-drain that would otherwise
    # follow sleep #2, so no 3rd receive_steps() call happens.
    assert agent._sdk_agent.conversation.receive_steps_call_count == 2
    assert agent.pending_turn is not None
    bash = next(c for c in agent.pending_turn.commands if c.tool_name == "Bash")
    assert bash.result_status == "unknown"


async def test_communicate_respects_should_stop_during_poll(monkeypatch):
    """A cooperative-stop request arriving during the poll phase must be
    honored before the next re-drain, not ignored until the job finishes."""
    from coder_eval.agents import antigravity_agent

    monkeypatch.setattr(antigravity_agent.asyncio, "sleep", _no_sleep)

    batch1 = [
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "bg1", {"command_line": "sleep 999"})],
        ),
        _step("TEXT_RESPONSE", "DONE", content="started", complete=True, usage=_usage(10, 0, 1, 0)),
    ]
    batch2 = [  # must never be drained -- should_stop fires right after the sleep
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[
                _tc("run_command", "bg1", {"command_line": "sleep 999", "exit_code": 0, "combined_output": "x"})
            ],
        ),
    ]
    agent = _agent_with_steps([batch1, batch2])
    conv = agent._sdk_agent.conversation

    call_count = 0

    def should_stop() -> bool:
        nonlocal call_count
        call_count += 1
        return call_count > 2  # False for batch1's 2 steps; True on the post-sleep check

    await agent.communicate("do it", should_stop=should_stop)

    assert conv.receive_steps_call_count == 1  # the poll's re-drain never happened
    assert conv.cancel_call_count == 1


class _TwoLayerReentrancyGuardedConversation:
    """A fake Conversation that reproduces the real SDK's two async-generator layers.

    ``receive_steps()`` (the Conversation layer ``_drain()`` iterates) delegates
    to a connection-layer generator, and the ``_is_receiving`` re-entrancy flag
    lives on that INNER generator, cleared only in its own ``finally``.

    HAZARD: do not collapse this to one layer. Closing the outer generator does
    not synchronously close the inner one, and only the two-layer shape
    reproduces the transient ``RuntimeError`` that ``_drain()`` retries past.

    Rationale: .claude/notes/agents.md § The receive_steps re-entrancy window"""

    last_response = ""

    def __init__(self, batches):
        self._batches = list(batches)
        self._batch_index = 0
        self._is_receiving = False  # lives on the "connection" layer, like the real SDK
        self.receive_steps_call_count = 0
        self.meter = _UsageMeter()

    @property
    def total_usage(self):
        return self.meter.read()

    async def send(self, prompt, **kwargs):
        return None

    async def _connection_receive_steps(self):
        if self._is_receiving:
            raise RuntimeError("Concurrent receive_steps() calls are not supported on this connection.")
        self._is_receiving = True
        try:
            batch = self._batches[self._batch_index] if self._batch_index < len(self._batches) else []
            self._batch_index += 1
            for s in batch:
                yield self.meter.feed(s)
        finally:
            self._is_receiving = False

    async def receive_steps(self):
        # The "Conversation" layer: delegates to the connection layer exactly
        # like the real SDK's Conversation.receive_steps() does.
        self.receive_steps_call_count += 1
        async for step in self._connection_receive_steps():
            yield step

    async def cancel(self):
        return None


async def test_communicate_recovers_from_transient_reentrancy_after_cooperative_stop():
    """A cooperative-stop break on a PRIOR communicate() call can leave the
    real SDK's inner (connection-layer) generator not-yet-closed for a short
    window, since asyncio's async-gen finalizer runs it on a LATER event-loop
    turn, not synchronously when the outer generator is aclose()'d (confirmed
    live against the real two-layer delegation shape -- round-3 review finding;
    see _drain()'s docstring). The NEXT communicate() call must recover by
    retrying past that window (mirroring the SDK's own Conversation.send()
    handling of this exact RuntimeError) instead of crashing with
    AgentCrashError."""
    from pathlib import Path

    batch1 = [
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "bg1", {"command_line": "sleep 999"})],
        ),
        _step("TEXT_RESPONSE", "DONE", content="started", complete=True, usage=_usage(10, 0, 1, 0)),
    ]
    batch2 = [
        _step("TEXT_RESPONSE", "DONE", content="second turn", complete=True, usage=_usage(5, 0, 1, 0)),
    ]
    conversation = _TwoLayerReentrancyGuardedConversation([batch1, batch2])
    agent = AntigravityAgent(parse_agent_config(type="antigravity"))
    agent.working_directory = Path("/tmp")
    agent._sdk_agent = SimpleNamespace(conversation=conversation, is_started=True)

    await agent.communicate("do it", should_stop=lambda: True)  # breaks after the first step

    # Without the retry, this second call raises AgentCrashError wrapping the
    # fake's RuntimeError (verified live before the fix landed). With it, the
    # transient window clears within a couple of asyncio.sleep(0) yields and
    # the second turn's real content is delivered, not silently dropped.
    tr = await agent.communicate("do it again")
    assert tr.agent_output == "second turn"


async def test_communicate_poll_budget_exhausted_finalizes_via_existing_timeout_path(monkeypatch):
    """A watchdog timeout landing during the poll loop's re-drain (not the first
    drain) must surface as TurnTimeoutError via the SAME existing exception
    branch -- the poll loop must not create a second, inconsistent timeout path.

    Uses ``_WatchdogFiresLater`` (not ``_FiringWatchdog``, which fires at entry
    and would make the loop's head condition skip the poll cycle entirely, per
    round-3 review) so ``state.timeout_hit`` only flips once a re-drain is
    genuinely in flight -- mirroring the real watchdog, whose ``on_timeout``
    callback and the ``CancelledError`` it triggers are the same causal event,
    not two independently-timed ones."""
    from coder_eval.agents import antigravity_agent
    from coder_eval.errors import TurnTimeoutError

    monkeypatch.setattr(antigravity_agent.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr("coder_eval.agents.antigravity_agent.ThreadedWatchdog", _WatchdogFiresLater)

    class _FiresWatchdogThenCancelsOnSecondDrain:
        last_response = ""

        def __init__(self) -> None:
            self.call_count = 0
            self.meter = _UsageMeter()

        @property
        def total_usage(self):
            return self.meter.read()

        async def send(self, prompt, **kwargs):
            return None

        async def receive_steps(self):
            self.call_count += 1
            if self.call_count == 1:
                yield _step(
                    "TOOL_CALL",
                    "ACTIVE",
                    target="TARGET_ENVIRONMENT",
                    tool_calls=[_tc("run_command", "bg1", {"command_line": "sleep 999"})],
                )
                yield self.meter.feed(
                    _step("TEXT_RESPONSE", "DONE", content="started", complete=True, usage=_usage(10, 0, 1, 0))
                )
            else:
                assert _WatchdogFiresLater.captured_on_timeout is not None
                _WatchdogFiresLater.captured_on_timeout()
                raise asyncio.CancelledError
                yield  # pragma: no cover - makes this an async generator

        async def cancel(self):
            return None

    from pathlib import Path

    agent = AntigravityAgent(parse_agent_config(type="antigravity"))
    agent.working_directory = Path("/tmp")
    conversation = _FiresWatchdogThenCancelsOnSecondDrain()
    agent._sdk_agent = SimpleNamespace(conversation=conversation, is_started=True)

    with pytest.raises(TurnTimeoutError):
        await agent.communicate("x", timeout=30.0)
    assert conversation.call_count == 2  # the re-drain genuinely ran, not skipped
    assert agent.pending_turn is not None
    assert agent.pending_turn.crashed is True

    await agent.discard_pending_turn()
    assert agent.pending_turn is None


# --- env_path_prepend / mock-CLI PATH shadowing -----------------------------------
#
# The mock dirs reach the localharness through the SDK's per-agent ``env`` seam
# (LocalAgentConfig.env), which the SDK merges over os.environ at Popen time. Mock
# CLIs shadow real ones only if those dirs sit at the FRONT of the merged PATH, so
# an inverted join order (mocks at the back) must fail here. The process env is
# never mutated, which is what lets two tasks start harnesses concurrently.


def _ni() -> dict[str, str]:
    """The non-interactive variables the overlay adds: those the (possibly
    monkeypatched) process env does not already set."""
    from coder_eval.agents import antigravity_agent

    return {k: v for k, v in antigravity_agent._NONINTERACTIVE_ENV.items() if k not in antigravity_agent.os.environ}


async def test_harness_env_prepends_path_in_order(monkeypatch):
    """Mock dirs land at the FRONT of the overlay PATH, in order, ahead of the parent's."""
    monkeypatch.setenv("PATH", "/parent/bin")
    agent = AntigravityAgent(parse_agent_config(type="antigravity"))
    agent._env_path_prepend = ["/sandbox/mocks", "/sandbox/bins"]

    assert agent._harness_env() == {
        **_ni(),
        "PATH": f"/sandbox/mocks{os.pathsep}/sandbox/bins{os.pathsep}/parent/bin",
    }


async def test_harness_env_without_prepend_is_the_noninteractive_overlay(monkeypatch):
    """No mock dirs → the overlay is just the non-interactive variables; PATH is inherited."""
    from coder_eval.agents import antigravity_agent

    monkeypatch.setattr(antigravity_agent.os, "environ", {"PATH": "/parent/bin"})
    agent = AntigravityAgent(parse_agent_config(type="antigravity"))

    assert agent._harness_env() == antigravity_agent._NONINTERACTIVE_ENV


async def test_harness_env_keeps_an_inherited_noninteractive_value(monkeypatch):
    """A variable the environment already sets is left to inheritance, not overridden."""
    from coder_eval.agents import antigravity_agent

    monkeypatch.setattr(antigravity_agent.os, "environ", {"PATH": "/parent/bin", "CI": "false"})
    env = AntigravityAgent(parse_agent_config(type="antigravity"))._harness_env()

    assert env is not None and "CI" not in env
    assert env["npm_config_yes"] == "true"


async def test_harness_env_none_when_nothing_to_add(monkeypatch):
    """Every non-interactive variable already set and no mock dirs → no overlay at all,
    so the SDK spawns with a plain inherited env."""
    from coder_eval.agents import antigravity_agent

    monkeypatch.setattr(
        antigravity_agent.os, "environ", {"PATH": "/parent/bin", **antigravity_agent._NONINTERACTIVE_ENV}
    )
    agent = AntigravityAgent(parse_agent_config(type="antigravity"))

    assert agent._harness_env() is None


async def test_harness_env_never_mutates_process_env(monkeypatch):
    """Building the overlay leaves os.environ untouched — the whole point of the seam."""
    monkeypatch.setenv("PATH", "/parent/bin")
    agent = AntigravityAgent(parse_agent_config(type="antigravity"))
    agent._env_path_prepend = ["/sandbox/mocks"]

    agent._harness_env()

    assert os.environ["PATH"] == "/parent/bin"


def test_installed_sdk_still_exposes_the_env_seam():
    """Pin the SDK-side half of the contract the rest of this section fakes.

    Every other env test stubs ``LocalAgentConfig``, so they prove only that we
    build the right kwarg. If a future ``google-antigravity`` bump dropped or
    renamed ``env``, all of them would still pass while mock CLIs silently
    stopped shadowing and the agent called the real tool instead — the exact
    silent-wrong-mode this seam exists to prevent. So assert against the real
    class: the field exists and round-trips.
    """
    config_mod = pytest.importorskip("google.antigravity.connections.local.local_connection_config")

    assert "env" in config_mod.LocalAgentConfig.model_fields
    cfg = config_mod.LocalAgentConfig(env={"PATH": "/sandbox/mocks:/usr/bin"})
    assert cfg.env == {"PATH": "/sandbox/mocks:/usr/bin"}
    # Omitted must stay None, not {} — the connection reads `is not None` to decide
    # whether to build a merged env at all, so {} would spawn with a rebuilt env
    # for every task instead of plain inheritance.
    assert config_mod.LocalAgentConfig().env is None


async def test_harness_env_resolves_path_key_case_insensitively(monkeypatch):
    """A non-uppercase PATH key (e.g. Windows 'Path') is reused, so the merge overrides it.

    The SDK merges as ``{**os.environ, **env}``; keying the overlay 'PATH' against an
    inherited 'Path' would add a sibling entry and leave the real PATH in force.
    """
    from coder_eval.agents import antigravity_agent

    monkeypatch.setattr(antigravity_agent.os, "environ", {"Path": "/parent/bin"})
    agent = AntigravityAgent(parse_agent_config(type="antigravity"))
    agent._env_path_prepend = ["/sandbox/mocks"]

    assert agent._harness_env() == {**_ni(), "Path": f"/sandbox/mocks{os.pathsep}/parent/bin"}


async def test_harness_env_handles_absent_path(monkeypatch):
    """When PATH is unset, the overlay is just the mock dirs (no stray separator tail)."""
    from coder_eval.agents import antigravity_agent

    monkeypatch.setattr(antigravity_agent.os, "environ", {})
    agent = AntigravityAgent(parse_agent_config(type="antigravity"))
    agent._env_path_prepend = ["/sandbox/mocks"]

    assert agent._harness_env() == {**_ni(), "PATH": f"/sandbox/mocks{os.pathsep}"}


async def test_concurrent_starts_get_isolated_mock_dirs(monkeypatch, tmp_path):
    """Two agents starting concurrently each see ONLY their own mock dirs.

    The defect this replaces: with a process-wide PATH mutation, agent B's harness
    could spawn inside agent A's mutated-PATH window and resolve run_command against
    A's mock CLIs for B's entire session. With the per-agent env seam the two configs
    are independent, so overlapping starts cannot contaminate each other.
    """
    monkeypatch.setenv("PATH", "/parent/bin")
    configs: list[Any] = []
    a_entered = asyncio.Event()

    class _FakeSdkAgent:
        def __init__(self, cfg):
            self._first = not configs
            configs.append(cfg)

        async def __aenter__(self):
            if self._first:
                # A parks inside its spawn so B's start() fully overlaps it.
                a_entered.set()
                await asyncio.sleep(0.05)
            return self

        async def __aexit__(self, *exc):
            return False

    _install_fake_sdk(monkeypatch, _FakeSdkAgent)

    a = AntigravityAgent(parse_agent_config(type="antigravity"))
    b = AntigravityAgent(parse_agent_config(type="antigravity"))

    task_a = asyncio.create_task(a.start(str(tmp_path), env_path_prepend=["/a/mocks"]))
    await a_entered.wait()
    await b.start(str(tmp_path), env_path_prepend=["/b/mocks"])
    # Bounded: if a start ever serializes behind the other again, fail the test
    # rather than hang the suite waiting for a task that will never finish.
    await asyncio.wait_for(task_a, timeout=10)

    envs = [c.env for c in configs]
    assert envs == [
        {**_ni(), "PATH": f"/a/mocks{os.pathsep}/parent/bin"},
        {**_ni(), "PATH": f"/b/mocks{os.pathsep}/parent/bin"},
    ]
    assert os.environ["PATH"] == "/parent/bin"  # process env untouched throughout


async def test_start_passes_env_path_prepend_to_sdk_config(monkeypatch, tmp_path):
    """start(env_path_prepend=[...]) reaches LocalAgentConfig.env, not the process env.

    The SDK is stubbed via sys.modules so this needs no google-antigravity install.
    """
    monkeypatch.setenv("PATH", "/parent/bin")
    configs: list[Any] = []

    class _FakeSdkAgent:
        def __init__(self, cfg):
            configs.append(cfg)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    _install_fake_sdk(monkeypatch, _FakeSdkAgent)

    agent = AntigravityAgent(parse_agent_config(type="antigravity"))
    await agent.start(str(tmp_path), env_path_prepend=["/sandbox/mocks", "/sandbox/bins"])

    assert agent._env_path_prepend == ["/sandbox/mocks", "/sandbox/bins"]
    assert configs[0].env == {
        **_ni(),
        "PATH": f"/sandbox/mocks{os.pathsep}/sandbox/bins{os.pathsep}/parent/bin",
    }
    assert os.environ["PATH"] == "/parent/bin"  # never mutated


async def test_start_passes_only_the_noninteractive_env_when_no_mock_dirs(monkeypatch, tmp_path):
    """Without mock dirs the SDK gets just the non-interactive overlay; PATH is inherited."""
    from coder_eval.agents import antigravity_agent

    monkeypatch.setattr(antigravity_agent.os, "environ", {"PATH": "/parent/bin"})

    class _FakeSdkAgent:
        def __init__(self, cfg):
            configs.append(cfg)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    configs: list[Any] = []
    _install_fake_sdk(monkeypatch, _FakeSdkAgent)

    agent = AntigravityAgent(parse_agent_config(type="antigravity"))
    await agent.start(str(tmp_path))

    assert configs[0].env == antigravity_agent._NONINTERACTIVE_ENV


# --- permission_mode ----------------------------------------------------------------
#
# The local harness has one mode: policies are hardcoded to allow_all, so no
# permission_mode confines it. These pin that as intended behavior rather than an
# oversight — the write boundary is the sandbox driver, and a headless eval has
# nobody to approve anything.


def _agent(**cfg) -> AntigravityAgent:
    return AntigravityAgent(parse_agent_config(type="antigravity", **cfg))


@pytest.mark.parametrize("mode", ["default", "acceptEdits", "plan", "bypassPermissions"])
async def test_permission_mode_never_confines_the_harness(monkeypatch, tmp_path, mode: str):
    """permission_mode is not honored here: every mode stays fully autonomous.

    coder_eval's write boundary is the driver (docker container / ephemeral tempdir),
    not the agent — same deliberate stance as Codex. A mode that silently switched the
    policy list would make an A/B across harnesses incomparable.
    """
    configs: list[Any] = []

    class _FakeSdkAgent:
        def __init__(self, cfg):
            configs.append(cfg)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    _install_fake_sdk(monkeypatch, _FakeSdkAgent)

    await _agent(permission_mode=mode).start(str(tmp_path))

    assert [p.kind for p in configs[0].policies] == ["allow_all"]


# --- allowed_tools / disallowed_tools --------------------------------------------------
#
# Mapped onto the harness's builtin toolset (CapabilitiesConfig), so an experiment's
# allowlist confines Antigravity the way it confines Claude Code and Codex.


def _capabilities(**cfg):
    return _agent(**cfg)._tool_capabilities(
        SimpleNamespace(BuiltinTools=_FakeBuiltinTools, CapabilitiesConfig=SimpleNamespace)
    )


def test_tool_capabilities_none_without_tool_lists():
    """No allowed_tools / disallowed_tools → no CapabilitiesConfig, so the harness keeps its defaults."""
    assert _capabilities() is None


def test_allowed_tools_map_to_enabled_builtins():
    """The default experiment allowlist enables exactly the matching default builtins, plus
    `finish`, `schedule` and `invoke_subagent`.

    `Skill` has no builtin (skills load through skills_paths) and is skipped; `Glob` / `Grep`
    map to tools the harness ships off, so they stay off; web search and the rest stay off, as
    they do for Claude Code under the same list.
    """
    caps = _capabilities(allowed_tools=["Bash", "Read", "Write", "Edit", "Glob", "Grep", "Skill"])

    assert [t.value for t in caps.enabled_tools] == [
        "create_file",
        "edit_file",
        "finish",
        "invoke_subagent",
        "run_command",
        "schedule",
        "view_file",
    ]


def test_allowlist_never_enables_tools_the_harness_ships_off():
    caps = _capabilities(allowed_tools=["Bash", "Glob", "Grep", "LS", "AskUserQuestion"])

    assert {t.value for t in caps.enabled_tools} == {"run_command", "finish", "schedule", "invoke_subagent"}


def test_disallowed_tools_map_to_disabled_builtins():
    caps = _capabilities(disallowed_tools=["Task", "WebSearch", "TodoWrite"])

    assert [t.value for t in caps.disabled_tools] == ["run_workflow", "search_web"]


def test_withheld_subagents_turn_off_the_workflow_builtin():
    """`run_workflow` starts subagents too, so withholding `Task` turns it off on every path."""
    allowed = _capabilities(allowed_tools=["Bash", "run_workflow"])
    denied = _capabilities(disallowed_tools=["start_subagent"])

    assert "run_workflow" not in {t.value for t in allowed.enabled_tools}
    assert [t.value for t in denied.disabled_tools] == ["run_workflow"]


def test_a_scoped_entry_restricts_because_builtins_cannot_be_scoped():
    allowed = _capabilities(allowed_tools=["Bash", "WebFetch(domain:example.com)"])
    denied = _capabilities(disallowed_tools=["WebFetch(domain:example.com)"])

    assert "read_url_content" not in {t.value for t in allowed.enabled_tools}
    assert [t.value for t in denied.disabled_tools] == ["read_url_content"]


def test_disallowed_tools_are_removed_from_the_allowlist():
    """The SDK takes an allowlist OR a denylist, so with both the denied tools leave the allowlist."""
    caps = _capabilities(allowed_tools=["Bash", "Read", "WebSearch"], disallowed_tools=["WebSearch"])

    assert {t.value for t in caps.enabled_tools} == {
        "run_command",
        "view_file",
        "finish",
        "schedule",
        "invoke_subagent",
    }


@pytest.mark.parametrize(
    ("cfg", "denied"),
    [
        ({}, []),
        ({"allowed_tools": ["Bash", "Task"]}, []),
        ({"allowed_tools": ["Bash", "Read"]}, ["invoke_subagent", "run_workflow"]),
        ({"disallowed_tools": ["Task"]}, ["invoke_subagent", "run_workflow"]),
        ({"disallowed_tools": ["start_subagent"]}, ["invoke_subagent", "run_workflow"]),
        ({"allowed_tools": ["Bash", "Task"], "disallowed_tools": ["Task"]}, ["invoke_subagent", "run_workflow"]),
    ],
)
async def test_subagent_calls_are_denied_unless_task_is_allowed(monkeypatch, tmp_path, cfg, denied):
    """`invoke_subagent` stays on so the harness keeps its default system prompt, whose only
    "you will be notified, do not poll" guidance sits in its subagents section. A subagent the
    tool lists withhold is denied at both calls that can run one instead."""
    configs: list[Any] = []

    class _FakeSdkAgent:
        def __init__(self, cfg):
            configs.append(cfg)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    _install_fake_sdk(monkeypatch, _FakeSdkAgent)

    await _agent(**cfg).start(str(tmp_path))

    assert [p.tool for p in configs[0].policies if p.kind == "deny"] == denied


async def test_start_passes_tool_capabilities_to_sdk_config(monkeypatch, tmp_path):
    configs: list[Any] = []

    class _FakeSdkAgent:
        def __init__(self, cfg):
            configs.append(cfg)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    _install_fake_sdk(monkeypatch, _FakeSdkAgent)

    await _agent(allowed_tools=["Bash", "Read"]).start(str(tmp_path))

    assert {t.value for t in configs[0].capabilities.enabled_tools} == {
        "run_command",
        "view_file",
        "finish",
        "schedule",
        "invoke_subagent",
    }


def test_installed_sdk_accepts_the_tool_capabilities():
    """Pin the SDK-side half: the real CapabilitiesConfig takes what we build and
    every mapped name is a real builtin, so a renamed tool fails here, not live."""
    types = pytest.importorskip("google.antigravity").types
    builtin = {t.value for t in types.BuiltinTools}

    mapped = set(agent_module._CLAUDE_TO_ANTIGRAVITY_TOOL_MAP.values()) | agent_module._ALWAYS_ENABLED_TOOLS
    assert mapped <= builtin
    assert set(agent_module._ANTIGRAVITY_TO_CLAUDE_TOOL_MAP) <= builtin
    caps = _agent(allowed_tools=["Bash", "Read", "Write", "Edit", "Glob", "Grep", "Skill"])._tool_capabilities(types)
    assert isinstance(caps, types.CapabilitiesConfig)
    assert types.BuiltinTools.INVOKE_SUBAGENT in caps.enabled_tools
    assert types.BuiltinTools.FIND_FILE not in caps.enabled_tools
    denied = _agent(disallowed_tools=["Task"])._tool_capabilities(types)
    assert denied.disabled_tools == [types.BuiltinTools.RUN_WORKFLOW]


def test_the_stubbed_sdk_matches_the_installed_one():
    """The fake builtins and the mirrored thinking levels track the real SDK, so a new
    builtin or level fails here, not in a live run."""
    types = pytest.importorskip("google.antigravity").types

    assert {t.value for t in _FakeBuiltinTools} == {t.value for t in types.BuiltinTools}
    assert {t.value for t in _FakeBuiltinTools.default()} == {t.value for t in types.BuiltinTools.default()}
    assert set(get_args(ThinkingLevel.__value__)) == {level.value for level in types.ThinkingLevel}


# --- max_turns cap -------------------------------------------------------------------
#
# max_turns caps main-thread model API calls, Claude Code's unit. A call opens at its
# first new MODEL step and closes with its usage, and the cap fires when call
# max_turns + 1 opens, on the same step-loop boundary as the cooperative stop.


def _tool_steps(count: int, first_index: int = 1) -> list:
    """`count` API calls that each run one tool: a new MODEL step carrying the call's usage, then its DONE step."""
    steps = []
    for i in range(count):
        call = _tc("run_command", f"t{i}", {"command_line": f"echo {i}"})
        steps.append(
            _step(
                "TOOL_CALL",
                "ACTIVE",
                target="TARGET_ENVIRONMENT",
                tool_calls=[call],
                usage=_usage(10, 0, 5, 0),
                step_index=first_index + i,
            )
        )
        done = _tc("run_command", f"t{i}", {"command_line": f"echo {i}", "exit_code": 0, "combined_output": str(i)})
        steps.append(
            _step("TOOL_CALL", "DONE", target="TARGET_ENVIRONMENT", tool_calls=[done], step_index=first_index + i)
        )
    return steps


def _resolved(record) -> list[str]:
    return [c.tool_id for c in record.commands if c.result_status != "unknown"]


async def test_max_turns_caps_api_calls():
    """The stream offers 5 calls; max_turns=2 stops as the third opens and never pulls the rest."""
    agent = _agent_with_steps(_tool_steps(5))

    record = await agent.communicate("go", max_turns=2)

    assert _resolved(record) == ["t0", "t1"]
    assert record.max_turns_exhausted is True
    assert record.num_turns == 3


async def test_max_turns_keeps_the_last_allowed_call_whole():
    """The last allowed call keeps its tool result: the cap fires only once the next call opens."""
    agent = _agent_with_steps(_tool_steps(3))

    record = await agent.communicate("go", max_turns=1)

    assert record.commands[0].result_status == "success"
    assert record.commands[0].result_summary == "0"


async def test_a_final_reply_on_the_last_allowed_call_completes():
    reply = _step("TEXT_RESPONSE", "DONE", content="done", complete=True, usage=_usage(10, 0, 5, 0), step_index=2)
    agent = _agent_with_steps([*_tool_steps(1), reply])

    record = await agent.communicate("go", max_turns=2)

    assert record.max_turns_exhausted is False
    assert record.num_turns == 2


async def test_under_the_cap_completes_normally():
    agent = _agent_with_steps(_tool_steps(2))

    record = await agent.communicate("go", max_turns=5)

    assert len(record.commands) == 2
    assert record.max_turns_exhausted is False
    assert record.num_turns == 2


async def test_no_max_turns_is_uncapped():
    """None must preserve the pre-existing behavior exactly."""
    agent = _agent_with_steps(_tool_steps(4))

    record = await agent.communicate("go")

    assert len(record.commands) == 4
    assert record.max_turns_exhausted is False


async def test_cooperative_stop_outranks_the_cap():
    """Both firing on the same step reports STOPPED_EARLY — the more specific reason."""
    agent = _agent_with_steps(_tool_steps(5))
    polls: list[int] = []

    def should_stop() -> bool:
        polls.append(1)
        return len(polls) >= 3  # the poll after call 2 opens, where max_turns=1 also fires

    record = await agent.communicate("go", max_turns=1, should_stop=should_stop)

    assert record.max_turns_exhausted is False
    assert _resolved(record) == ["t0"]


async def test_cap_reached_on_a_poll_redrain_stops_polling(monkeypatch):
    """The cap and the background-poll loop share a boundary.

    A turn that backgrounds work drains, polls, and re-drains — so a poll cycle can
    be the cycle that reaches the cap. The re-drain honors it (the check lives in
    ``_drain``, which both paths call), and the loop must then stop polling rather
    than keep waiting out the background job on a run that is already over.
    """
    from coder_eval.agents import antigravity_agent

    monkeypatch.setattr(antigravity_agent.asyncio, "sleep", _no_sleep)

    bg = _tc("run_command", "bg1", {"command_line": "sleep 999"})
    batch1 = [
        _step(
            "TOOL_CALL", "ACTIVE", target="TARGET_ENVIRONMENT", tool_calls=[bg], usage=_usage(10, 0, 5, 0), step_index=1
        )
    ]
    # The re-drain kicks off a SECOND background job in call 2, closes the first, and
    # opens call 3, which reaches the cap (2) with an orphan still ACTIVE. Both exit
    # conditions are live at once, and the cap has to win: otherwise the loop keeps
    # polling out a background job on a run that is already over.
    batch2 = [
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "bg2", {"command_line": "sleep 999"})],
            usage=_usage(10, 0, 5, 0),
            step_index=2,
        ),
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[
                _tc("run_command", "bg1", {"command_line": "sleep 999", "exit_code": 0, "combined_output": "x"})
            ],
            step_index=1,
        ),
        *_tool_steps(1, first_index=3),
    ]
    batch3 = _tool_steps(2, first_index=4)  # must never be drained
    agent = _agent_with_steps([batch1, batch2, batch3])
    conv = agent._sdk_agent.conversation

    record = await agent.communicate("go", max_turns=2)

    assert record.max_turns_exhausted is True
    # The still-open calls are force-closed and recorded as unresolved rather than
    # dropped, so the trajectory shows what was interrupted.
    assert _resolved(record) == ["bg1"]
    assert [c.tool_id for c in record.commands if c.result_status == "unknown"] == ["bg2", "t0"]
    assert conv.receive_steps_call_count == 2  # initial drain + one poll re-drain, then stop
    assert conv.cancel_call_count == 1


# ---------------------------------------------------------------------------
# Generation window
#
# Each flush publishes a real window. This harness interleaves tool calls into
# one generation, so a window legitimately contains tool time, which the
# central `subtract_tool_time` takes back out.
# ---------------------------------------------------------------------------

_CLOCK_BASE = datetime(2026, 1, 1, 12, 0, 0)


class _Clock:
    """Controlled stand-in for the reducer's clocks — a `TurnClock` and `time`.

    ONE monotonically advancing counter, read by both: every read — the turn
    clock's `now()` or `time.monotonic()` — costs TICK_MS. The timeline is
    driven by read ORDER, not by elapsed time, which pins the arithmetic exactly.

    HAZARD: every wall stamp the reducer records derives from its `TurnClock`,
    so patching the module's `datetime` instead reaches nothing and the tests
    silently measure the real clock. `time` stays patched because
    `duration_seconds` and the poll deadlines read `time.monotonic()` directly.
    """

    TICK_MS = 100.0

    def __init__(self) -> None:
        self.ms = 0.0

    def _advance(self) -> float:
        self.ms += self.TICK_MS
        return self.ms

    def monotonic(self) -> float:
        return self._advance() / 1000.0

    def now(self) -> datetime:
        return _CLOCK_BASE + timedelta(milliseconds=self._advance())


def _install_clock(monkeypatch, clock: _Clock) -> None:
    """Hand the reducer this clock for the turn it is about to build.

    `TurnClock` is replaced by a factory rather than the fake being passed
    positionally, because the state — and therefore its clock — is built
    inside `communicate()`, out of the caller's reach. One typed seam, and the
    stand-in has to satisfy `now()`.
    """
    monkeypatch.setattr(agent_module, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(agent_module, "TurnClock", lambda: clock)


def _assistant(record):
    return [m for m in record.messages if m.role == "assistant"]


class TestBusyMs:
    """`busy_ms` is the UNION of tool intervals, clipped to the window.

    A scalar sum was wrong twice over: overlapping tools (this harness
    resolves several calls from one Step and backgrounds anything over ten
    seconds) get counted more than once, and a tool that opened before the
    window gets charged in full to it. Subtracting such a sum from a
    generation window understates generation and, with enough concurrency,
    drives it negative — reintroducing the 0.0 this change removes.
    """

    @staticmethod
    def _at(ms: float) -> datetime:
        return _CLOCK_BASE + timedelta(milliseconds=ms)

    def _busy(self, spans, lo=0, hi=10_000) -> float:
        from coder_eval.timing import busy_ms

        return busy_ms([(self._at(s), self._at(e)) for s, e in spans], self._at(lo), self._at(hi))

    def test_no_spans_is_zero(self):
        assert self._busy([]) == 0.0

    def test_a_single_span_is_its_own_length(self):
        assert self._busy([(100, 400)]) == 300.0

    def test_disjoint_spans_add(self):
        assert self._busy([(100, 200), (500, 700)]) == 300.0

    def test_overlapping_spans_count_once(self):
        # The defect: summing gives 400, but only 300ms of wall time was busy.
        assert self._busy([(100, 300), (200, 400)]) == 300.0

    def test_a_contained_span_adds_nothing(self):
        assert self._busy([(100, 900), (300, 400)]) == 800.0

    def test_adjacent_spans_merge_without_double_counting_the_seam(self):
        assert self._busy([(100, 200), (200, 300)]) == 200.0

    def test_input_order_does_not_matter(self):
        assert self._busy([(500, 700), (100, 300), (200, 400)]) == 500.0

    def test_a_span_is_clipped_to_the_window(self):
        # Opened before the window and closed after it: only the overlap counts.
        assert self._busy([(0, 5_000)], lo=1_000, hi=1_500) == 500.0

    def test_a_span_entirely_outside_the_window_is_dropped(self):
        assert self._busy([(0, 500)], lo=1_000, hi=2_000) == 0.0

    def test_a_zero_length_span_is_dropped(self):
        assert self._busy([(100, 100)]) == 0.0


async def test_concurrent_tools_do_not_over_subtract(monkeypatch):
    """Overlapping tool calls are subtracted once, not once each.

    Four calls opened by one Step and closed by the next overlap almost
    entirely. Summing their durations exceeded the window and clamped
    `generation_duration_ms` to 0.0 — the pre-change symptom, with a 0%
    breakdown on the task page and nothing failing.
    """
    _install_clock(monkeypatch, _Clock())
    opens = _step(
        "TOOL_CALL",
        "ACTIVE",
        target="TARGET_ENVIRONMENT",
        tool_calls=[_tc("run_command", f"t{i}", {"command_line": f"job{i}"}) for i in range(4)],
    )
    closes = _step(
        "TOOL_CALL",
        "DONE",
        target="TARGET_ENVIRONMENT",
        tool_calls=[_tc("run_command", f"t{i}", {"command_line": f"job{i}", "exit_code": 0}) for i in range(4)],
    )
    steps = [
        _step("THINKING", "DONE", thinking="first", usage=_usage(100, 0, 5, 5)),
        opens,
        closes,
        _step("THINKING", "DONE", thinking="second", usage=_usage(100, 0, 5, 5)),
    ]
    record = await _agent_with_steps(steps).communicate("go")

    second = _assistant(record)[1]
    tools = [c for c in record.commands if c.tool_id.startswith("t")]
    assert len(tools) == 4
    span_ms = (second.completed_at - second.started_at).total_seconds() * 1000.0
    summed_ms = sum(c.duration_ms or 0.0 for c in tools)

    assert summed_ms > span_ms, "fixture must make the naive sum exceed the window"
    assert second.generation_duration_ms > 0, "the naive sum clamped this to 0.0"
    # Union of the four overlapping intervals, not their sum.
    busy_ms = (
        max(c.execution_completed_at for c in tools) - min(c.execution_started_at for c in tools)
    ).total_seconds() * 1000.0
    assert second.generation_duration_ms == pytest.approx(span_ms - busy_ms)


async def test_generation_window_is_measured_not_zero():
    """Every streaming generation reports a real, positive window.

    Asserts the PROPERTY, not a millisecond value — this runs on the real
    clock, so only the shape is deterministic.
    """
    steps = [
        _step("THINKING", "DONE", thinking="first", usage=_usage(100, 0, 5, 5)),
        _step("THINKING", "DONE", thinking="second", usage=_usage(120, 0, 6, 4)),
    ]
    record = await _agent_with_steps(steps).communicate("go")

    messages = _assistant(record)
    assert len(messages) == 2
    for m in messages:
        assert m.generation_duration_ms is not None
        assert m.generation_duration_ms > 0
        assert m.started_at < m.completed_at


async def test_consecutive_windows_chain_end_to_start():
    """Message n+1 begins where message n ended — the mark IS the previous flush."""
    steps = [
        _step("THINKING", "DONE", thinking="a", usage=_usage(100, 0, 5, 5)),
        _step("THINKING", "DONE", thinking="b", usage=_usage(100, 0, 5, 5)),
        _step("TEXT_RESPONSE", "DONE", content="c", content_delta="c", complete=True, usage=_usage(100, 0, 5, 0)),
    ]
    record = await _agent_with_steps(steps).communicate("go")

    messages = _assistant(record)
    assert len(messages) == 3
    for earlier, later in pairwise(messages):
        assert later.started_at == earlier.completed_at


async def test_tool_execution_is_subtracted_from_the_window(monkeypatch):
    """A tool closing inside a generation is not counted as model time.

    This is the test that pins the design decision. Without it, "simplifying"
    the subtraction to a reset-on-tool-end passes everything else — and loses
    real model time, because a harness-local tool can close 8 ms after it opens
    while seconds of model time separate the two flushes around it.
    """
    clock = _Clock()
    _install_clock(monkeypatch, clock)
    steps = [
        _step("THINKING", "DONE", thinking="plan", usage=_usage(100, 0, 5, 5)),
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "t1", {"command_line": "ls"})],
        ),
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "t1", {"command_line": "ls", "exit_code": 0})],
        ),
        _step(
            "TEXT_RESPONSE", "DONE", content="done", content_delta="done", complete=True, usage=_usage(200, 0, 10, 0)
        ),
    ]
    record = await _agent_with_steps(steps).communicate("go")

    messages = _assistant(record)
    assert len(messages) == 2
    second = messages[1]
    bash = next(c for c in record.commands if c.tool_name == "Bash")

    # The window contains a 100ms tool call, so what is left of it was the
    # model generating. That relation is the assertion that matters, and it is
    # independent of the fixture's tick size.
    span_ms = (second.completed_at - second.started_at).total_seconds() * 1000.0
    assert bash.duration_ms == pytest.approx(100.0)
    assert second.generation_duration_ms == pytest.approx(span_ms - bash.duration_ms)

    # The absolute figures are artifacts of `_Clock`, which charges one TICK_MS
    # per clock READ: a flush reads the turn clock once, so on this fixture's
    # read-driven timeline the window is 300 and the 100ms tool, two reads
    # apart, leaves 200.
    assert span_ms == pytest.approx(300.0)
    assert second.generation_duration_ms == pytest.approx(200.0)


async def test_a_straddling_tool_is_charged_only_for_its_in_window_part(monkeypatch):
    """A tool open across a flush is clipped to the window it is subtracted from.

    `t1` opens before the first flush and closes after it. Only the part that
    elapsed INSIDE the second window is not generation time there; charging
    its full duration would understate generation and, with a long enough
    overhang, drive the result to a clamped 0.0 — the very value this change
    exists to stop publishing.
    """
    _install_clock(monkeypatch, _Clock())
    steps = [
        # t1 opens here and stays open across the first flush.
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "t1", {"command_line": "slow"})],
        ),
        # t2 opens and closes entirely inside the first window.
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "t2", {"command_line": "quick"})],
        ),
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "t2", {"command_line": "quick", "exit_code": 0})],
        ),
        _step("THINKING", "DONE", thinking="first", usage=_usage(100, 0, 5, 5)),
        # t1 closes in the SECOND window, carrying the first window's overhang.
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "t1", {"command_line": "slow", "exit_code": 0})],
        ),
        _step("THINKING", "DONE", thinking="second", usage=_usage(100, 0, 5, 5)),
    ]
    record = await _agent_with_steps(steps).communicate("go")

    second = _assistant(record)[1]
    slow = next(c for c in record.commands if c.tool_id == "t1")
    span_ms = (second.completed_at - second.started_at).total_seconds() * 1000.0
    in_window_ms = (slow.execution_completed_at - second.started_at).total_seconds() * 1000.0

    assert slow.duration_ms > span_ms, "fixture must produce a straddling tool"
    assert 0 < in_window_ms < slow.duration_ms, "part of the tool ran before this window"
    assert second.generation_duration_ms == pytest.approx(span_ms - in_window_ms)
    assert second.generation_duration_ms > 0


async def test_a_tool_still_open_at_the_flush_is_not_generation_time(monkeypatch):
    """The sibling of the straddle test above, for the window the tool opened IN.

    Pins: the part of a still-running call that has already elapsed at the flush
    is subtracted from that window, so generation plus that part equals the
    span. Counting it as model time books it twice (its own `duration_ms` counts
    it too), and the windows cover the turn end to end with no slack to absorb that.

    Rationale: .claude/notes/agents.md § Per-harness generation marks
    """
    _install_clock(monkeypatch, _Clock())
    steps = [
        # t1 opens here and is STILL RUNNING when the first window is cut.
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "t1", {"command_line": "slow"})],
        ),
        _step("THINKING", "DONE", thinking="first", usage=_usage(100, 0, 5, 5)),
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "t1", {"command_line": "slow", "exit_code": 0})],
        ),
        _step("THINKING", "DONE", thinking="second", usage=_usage(100, 0, 5, 5)),
    ]
    record = await _agent_with_steps(steps).communicate("go")

    first = _assistant(record)[0]
    slow = next(c for c in record.commands if c.tool_id == "t1")
    span_ms = (first.completed_at - first.started_at).total_seconds() * 1000.0
    # The part of t1 that had already run when this window was cut.
    in_window_ms = (first.completed_at - slow.execution_started_at).total_seconds() * 1000.0

    assert slow.execution_started_at < first.completed_at, "fixture must open the tool in this window"
    assert slow.execution_completed_at > first.completed_at, "...and leave it open across the flush"
    assert first.generation_duration_ms == pytest.approx(span_ms - in_window_ms)
    # The whole point: what the page shows as Generation plus what it shows as
    # Tool exec must still fit in the window they are shown against.
    assert first.generation_duration_ms + in_window_ms == pytest.approx(span_ms)


async def test_a_no_op_flush_does_not_move_the_mark(monkeypatch):
    """An empty generation must leave the open window alone.

    The early return in `_flush_generation` sits before any mark handling, so
    a usage_metadata step carrying nothing must not restart the measurement —
    otherwise the real generation that follows reports only the time since the
    empty one.
    """
    real = _step("THINKING", "DONE", thinking="real", usage=_usage(100, 0, 5, 5))
    # Zero usage and no content: reaches the flush, appends nothing.
    empty = _step("THINKING", "DONE", usage=_usage(0, 0, 0, 0))

    # Two runs off identical fresh clocks. The empty flush returns before any
    # clock read, so it must leave the window — and therefore the real
    # generation's recorded bounds — byte-identical.
    _install_clock(monkeypatch, _Clock())
    without = _assistant(await _agent_with_steps([real]).communicate("go"))

    _install_clock(monkeypatch, _Clock())
    with_empty = _assistant(await _agent_with_steps([empty, real]).communicate("go"))

    assert len(with_empty) == 1, "the empty generation must not produce a message"
    assert with_empty[0].started_at == without[0].started_at
    assert with_empty[0].generation_duration_ms == without[0].generation_duration_ms


async def test_generation_and_tool_time_account_for_the_turn():
    """Σ generation + Σ tool + head + tail lands inside the turn's own duration.

    Bounds, not equality: the fake conversation's own overhead sits in the
    residual. The HEAD is part of the sum because the first window opens at the
    first observed `Step`, not at turn entry, so the dispatch before it is a
    measured bucket rather than time inside msg0's generation.

    Rationale: .claude/notes/agents.md § First-generation window seeding
    """
    steps = [
        _step("THINKING", "DONE", thinking="plan", usage=_usage(100, 0, 5, 5)),
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "t1", {"command_line": "ls"})],
        ),
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "t1", {"command_line": "ls", "exit_code": 0})],
        ),
        _step(
            "TEXT_RESPONSE", "DONE", content="done", content_delta="done", complete=True, usage=_usage(200, 0, 10, 0)
        ),
    ]
    record = await _agent_with_steps(steps).communicate("go")

    gen_ms = sum(m.generation_duration_ms or 0.0 for m in _assistant(record))
    tool_ms = sum(c.duration_ms or 0.0 for c in record.commands)
    head_ms = record.harness_startup_ms or 0.0
    tail_ms = record.harness_teardown_ms or 0.0
    turn_ms = record.duration_seconds * 1000.0

    assert gen_ms > 0
    assert head_ms > 0, "the dispatch before the first Step is now a measured bucket, not 0.0"
    assert gen_ms + tool_ms + head_ms + tail_ms <= turn_ms

    # NO relative LOWER bound. This case runs on the REAL clock, so under parallel load
    # the denominator (`duration_seconds`) inflates while the measured buckets do not,
    # and any `>= share * turn_ms` assertion is a scheduler-noise detector. The exact
    # share is asserted in tests/test_timing_identity_contract.py on a scripted clock.
    # What an end-to-end run can honestly claim is left here.
    # Rationale: .claude/notes/timing.md § decompose_turn


async def test_timing_change_moves_no_token_bucket():
    """The window is three timing fields; the token buckets must not shift.

    Runs on a stream that also exercises the new timing, so a regression in
    `_flush_generation` shows up here as a token failure too.
    """
    steps = [
        _step("THINKING", "DONE", thinking="plan", usage=_usage(1000, 0, 10, 20)),
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "t1", {"command_line": "ls"})],
        ),
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "t1", {"command_line": "ls", "exit_code": 0})],
            usage=_usage(1200, 0, 15, 5),
        ),
        _step(
            "TEXT_RESPONSE", "DONE", content="done", content_delta="done", complete=True, usage=_usage(1300, 0, 30, 0)
        ),
    ]
    record = await _agent_with_steps(steps).communicate("go")

    assert record.token_usage is not None
    assert record.token_usage.output_tokens == (10 + 20) + (15 + 5) + (30 + 0)
    assert record.token_usage.uncached_input_tokens == 1000 + 1200 + 1300
    # The reconciliation invariant, via the shared SSOT helper rather than a
    # local re-implementation of two of its four buckets.
    assert_reconciliation(record.model_dump(mode="json"))
    assert all(m.generation_duration_ms is not None for m in _assistant(record))


async def test_the_published_window_reconciles_to_its_own_bounds(monkeypatch):
    """The reducer subtracted exactly the spans the record carries.

    The per-migrated-reducer check its three siblings gained when they moved
    onto `close_window`; antigravity could not have it until its span stopped
    being monotonic while these intervals were wall. `decompose_run.py` and the
    evalboard's Unaccounted cell both recompute the tool UNION from the
    recorded command spans and subtract it from the recorded window bounds, so
    this asserts the reducer fed the window that same set.
    """
    from coder_eval.timing import busy_ms

    _install_clock(monkeypatch, _Clock())
    steps = [
        _step("THINKING", "DONE", thinking="plan", usage=_usage(100, 0, 5, 5)),
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "t1", {"command_line": "ls"})],
        ),
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "t1", {"command_line": "ls", "exit_code": 0})],
        ),
        _step("THINKING", "DONE", thinking="second", usage=_usage(100, 0, 5, 5)),
    ]
    record = await _agent_with_steps(steps).communicate("go")

    second = _assistant(record)[1]
    spans = [
        (c.execution_started_at, c.execution_completed_at)
        for c in record.commands
        if c.execution_started_at is not None and c.execution_completed_at is not None
    ]
    span_ms = (second.completed_at - second.started_at).total_seconds() * 1000.0
    expected = span_ms - busy_ms(spans, second.started_at, second.completed_at)
    assert second.generation_duration_ms == pytest.approx(expected)


async def test_the_window_is_measured_without_relying_on_the_negative_clamp(monkeypatch):
    """A positive window, and no clamp underneath it.

    Pins: the span and the tool intervals share one clock basis, so `busy_ms`
    (which clips to the window and unions overlaps) cannot exceed the span, and
    no clamp publishes a `0.0` indistinguishable from a real instant generation.

    Rationale: .claude/notes/timing.md § TurnClock
    """
    _install_clock(monkeypatch, _Clock())
    steps = [
        _step("THINKING", "DONE", thinking="plan", usage=_usage(100, 0, 5, 5)),
        _step(
            "TOOL_CALL",
            "ACTIVE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "t1", {"command_line": "ls"})],
        ),
        _step(
            "TOOL_CALL",
            "DONE",
            target="TARGET_ENVIRONMENT",
            tool_calls=[_tc("run_command", "t1", {"command_line": "ls", "exit_code": 0})],
        ),
        _step("THINKING", "DONE", thinking="second", usage=_usage(100, 0, 5, 5)),
    ]
    record = await _agent_with_steps(steps).communicate("go")

    second = _assistant(record)[1]
    assert second.generation_duration_ms > 0.0
    assert second.completed_at > second.started_at
    # The branch and its debug line are deleted, not merely unreachable.
    source = inspect.getsource(agent_module)
    assert "Generation window went negative" not in source
    assert "_gen_mark_monotonic" not in source


async def test_each_turn_gets_a_fresh_clock():
    """A second turn on the same agent re-anchors rather than inheriting.

    One clock per turn is the rule: a clock outliving its turn would stamp the
    next one with the previous turn's wall origin, and over a long run would
    accumulate drift against real wall time.
    """
    step = _step("THINKING", "DONE", thinking="a", usage=_usage(100, 0, 5, 5))
    agent = _agent_with_steps([step])
    first = _assistant(await agent.communicate("go"))
    # The fake conversation yields one batch and is then spent, so borrow a
    # fresh one. The agent INSTANCE is deliberately the same: what is under
    # test is that its second turn builds its own clock rather than inheriting
    # the first turn's origin.
    agent._sdk_agent = _agent_with_steps([step])._sdk_agent
    second = _assistant(await agent.communicate("again"))

    assert first and second
    # Re-anchored: the later turn's window opens after the earlier one closed.
    assert second[0].started_at >= first[0].completed_at
    assert second[0].completed_at > second[0].started_at


class TestAntigravityFirstWindowReseed:
    """The first `Step` moves `_gen_mark_wall`; a later one must not.

    Driven at `_AntigravityTurnState` with an injected clock, NOT through
    `communicate()`: the fake conversation yields with no delay, so an
    end-to-end run cannot pin the MAGNITUDE — the two stamps land within
    microseconds of each other, so no assertion there could say the mark moved
    by the right amount.

    It can detect the mark moving at all, and does:
    `test_generation_and_tool_time_account_for_the_turn` asserts `head_ms > 0`
    and fails if the re-seed call is removed. These tests are the ones that say
    WHERE it moved to and that it moves only once.
    """

    BASE = datetime(2026, 9, 11, 9, 0, 0)

    class _Clock:
        def __init__(self, at_ms: float = 0.0) -> None:
            self.at_ms = at_ms

        def now(self) -> datetime:
            return TestAntigravityFirstWindowReseed.BASE + timedelta(milliseconds=self.at_ms)

    def _state(self, clock):
        from coder_eval.agents.antigravity_agent import _AntigravityTurnState
        from coder_eval.streaming.callbacks import CompositeStreamCallback
        from coder_eval.streaming.collector import EventCollector

        agent = AntigravityAgent(parse_agent_config(type="antigravity", model="gemini-3.5-flash"))
        collector = EventCollector()
        self.meter = _UsageMeter()
        return _AntigravityTurnState(
            agent=agent,
            emit=CompositeStreamCallback([collector]),
            task_id="t",
            turn_id="turn",
            collector=collector,
            user_input="go",
            iteration=1,
            model="gemini-3.5-flash",
            turn_start_time=0.0,
            clock=clock,
            cumulative_usage=self.meter.read,
        )

    def test_the_first_step_moves_the_mark_off_the_turn_entry_stamp(self):
        """Dispatch before the first Step is head, not the first generation.

        Before the re-seed the mark was stamped when the turn state was built,
        so this interval was published as generation — ~4.7 s per turn against
        a later-window median of 3.3 s.
        """
        clock = self._Clock()
        state = self._state(clock)
        assert state._gen_mark_wall == self.BASE

        clock.at_ms = 900  # dispatch + TTFT
        state.process_step(_step("THINKING", "ACTIVE", thinking="..."))

        assert state._gen_mark_wall == self.BASE + timedelta(milliseconds=900)

    def test_a_later_step_does_not_move_it(self):
        """Re-seeding more than once per turn is the defect, not the feature."""
        clock = self._Clock()
        state = self._state(clock)
        clock.at_ms = 900
        state.process_step(_step("THINKING", "ACTIVE", thinking="..."))
        seeded = state._gen_mark_wall

        clock.at_ms = 5000
        state.process_step(_step("THINKING", "ACTIVE", thinking="more"))

        assert state._gen_mark_wall == seeded

    def test_seeding_twice_by_hand_is_a_no_op_the_second_time(self):
        """The once-per-turn guard, stated outright rather than inferred."""
        clock = self._Clock()
        state = self._state(clock)
        clock.at_ms = 900
        state._seed_first_generation_window("MODEL")
        seeded = state._gen_mark_wall

        clock.at_ms = 5000
        state._seed_first_generation_window("MODEL")

        assert state._gen_mark_wall == seeded

    def test_a_flush_still_advances_the_mark_and_opens_at_the_reseeded_one(self):
        """The re-seed must not break the tiling it sits in front of."""
        clock = self._Clock()
        state = self._state(clock)
        clock.at_ms = 900
        state.process_step(_step("THINKING", "ACTIVE", thinking="plan"))
        clock.at_ms = 2000
        state.process_step(self.meter.feed(_step("THINKING", "DONE", thinking="plan", usage=_usage(100, 0, 5, 5))))

        message = _assistant(state)[0]
        assert message.started_at == self.BASE + timedelta(milliseconds=900), "opens at the RE-SEEDED mark"
        assert message.generation_duration_ms == pytest.approx(1100.0)
        assert state._gen_mark_wall == self.BASE + timedelta(milliseconds=2000), "and the flush advances it"

    def test_a_non_model_step_does_not_seed_the_window(self):
        """The field is MODEL output, and the SDK streams Steps that are not.

        `StepSource` carries SYSTEM and USER besides MODEL, and the SDK's event
        processor queues every `step_update` verbatim, so a turn can open with
        one. Seeding on it would put the mark before the model spoke and hand
        the remainder back to msg0's generation — the defect being fixed.
        """
        clock = self._Clock()
        state = self._state(clock)

        clock.at_ms = 400
        state.process_step(_step("SYSTEM_MESSAGE", "DONE", source="SYSTEM", content="compacting"))
        assert state._first_output_seen is False
        assert state._gen_mark_wall == self.BASE, "a system Step must not open the generation window"

        clock.at_ms = 900
        state.process_step(_step("THINKING", "ACTIVE", thinking="..."))
        assert state._gen_mark_wall == self.BASE + timedelta(milliseconds=900), "the first MODEL Step does"

    def test_a_turn_that_streams_no_step_keeps_the_turn_entry_mark(self):
        clock = self._Clock()
        state = self._state(clock)
        assert state._first_output_seen is False
        assert state._gen_mark_wall == self.BASE


class TestTheTurnBracketComesFromTheTurnClock:
    """CE064's behavioural half: the SOURCE of the two bracket stamps.

    This is the harness the defect was measured on. It holds its process across
    turns, so nothing happens between its last flush and its `AgentEndEvent`
    and its true tail is ~0.1 ms — the only scale at which the drift between a
    raw `datetime.now()` and a monotonic-derived stamp can flip a sign. It did:
    a tail of -0.017 ms, clamped and published as the `0.0` that means
    "measured, and instant".
    """

    @staticmethod
    def _steps():
        return [
            _step("THINKING", "DONE", thinking="plan", usage=_usage(100, 0, 5, 5)),
            _step(
                "TEXT_RESPONSE",
                "DONE",
                content="done",
                content_delta="done",
                complete=True,
                usage=_usage(200, 0, 10, 0),
            ),
        ]

    async def test_both_brackets_are_stamped_from_the_injected_clock(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(agent_module, "TurnClock", AnchoredClock)
        seen: list[Any] = []
        await _agent_with_steps(self._steps()).communicate("go", stream_callback=SimpleNamespace(on_event=seen.append))

        assert_bracket_on_the_clock(seen)

    async def test_the_tail_is_a_measurement_rather_than_a_clamped_zero(self, monkeypatch: pytest.MonkeyPatch):
        """The published defect, asserted directly.

        `harness_teardown_ms` was `0.0` here because `decompose_turn` clamped a
        negative produced by two clock bases. The strict `> 0.0` that catches a
        revert lives in `assert_overhead_is_measured`, which every harness
        shares — this harness is simply where the margin is thinnest, since it
        holds its process across turns and so has the shortest real tail.
        """
        monkeypatch.setattr(agent_module, "TurnClock", AnchoredClock)
        record = await _agent_with_steps(self._steps()).communicate("go")

        assert_overhead_is_measured(record)
