"""Launch a harness against a fake child and read back what it really received (arch#extension-spi).

The fake is a generated Python script: it answers ``--version``, writes an audit of the argv,
the environment, the working directory, the recorded stdin and the config files it was given,
logs every signal it took, and then runs whatever body the caller supplies. A contract row is
asserted against that file rather than against what the adapter believed it built.

One fake-CLI mechanism serves the conformance cases and the runner's own suites, so a scenario
is a body rather than a second kind of child.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import importlib.resources
import inspect
import io
import json
import os
import sys
import sysconfig
import textwrap
import time
import zipfile
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import AdapterFiles, EnvCapabilities, Environment, EnvSpec
from coder_eval.grading.agent_judge import SYSTEM_PROMPT, VerdictCapture, judge_agent_config, verdict_tool
from coder_eval.harness.attempt import AttemptResult, RunnerBudgets
from coder_eval.harness.base import Harness, adapter_files_of
from coder_eval.harness.launch import AdapterLaunch, LaunchSpec
from coder_eval.harness.protocol import HarnessVersionError, version_number
from coder_eval.harness.registry import load_harnesses, resolved_contract
from coder_eval.harness.replay import Replayable, replay
from coder_eval.harness.runner import TurnRunner
from coder_eval.harness.session import STOP_SIGNAL, AdapterTurn, credentials_message, turn_request
from coder_eval.kernel.ports import LiveVerdict
from coder_eval.kernel.timing import SHARING_PAUSE_SECONDS, SHARING_TRIES
from coder_eval.schema.inputs.agent_config import BaseAgentConfig
from coder_eval.schema.inputs.criteria import AgentJudgeCriterion
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.harness_contract import Enforcement, HarnessContract
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.inputs.sandbox import SandboxConfig
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import AttemptOutcome, Outcome, StopOutcome
from coder_eval.schema.records.extension import Applied, Requested, TrajectoryExtension, extension_of
from coder_eval.schema.records.stream import (
    AttemptEnded,
    HarnessLine,
    HarnessSource,
    RunnerLine,
    StopRequested,
    StreamOpened,
)
from coder_eval.schema.settings import Settings


__all__ = [
    "ADAPTER_STOP_EVENTS",
    "AUDIT_NAME",
    "CONFIG_FILES_VAR",
    "PROMPT",
    "STAGED_ROOT",
    "STOP_EVENTS",
    "STOP_ROW",
    "STOP_SIGNAL",
    "AdapterFiles",
    "Audit",
    "BelowRange",
    "Conformance",
    "ConformanceKit",
    "ContainerShapedEnvironment",
    "HostSteps",
    "ReplayCase",
    "RunnerBudgets",
    "adapter_turn",
    "assert_every_enforced_row_probed",
    "assert_replays_to_the_stored_trajectory",
    "assert_the_turn_stopped",
    "conformance_environment",
    "conformance_scenarios",
    "conformance_spec",
    "credentials_message",
    "enforced_rows",
    "host_turn_request",
    "judge_spec",
    "read_audit",
    "require_audit",
    "run_conformance",
    "write_fake_cli",
    "write_program",
]

AUDIT_NAME = "audit.json"
"""What the fake child writes beside itself, and what `read_audit` reads back."""

CONFIG_FILES_VAR = "FAKE_CONFIG_FILES"
"""The `os.pathsep`-joined paths the fake reads back into its audit."""

ENFORCED_FIELDS = ("system_prompt", "plugin_skills", "permission_mode", "allowed_tools", "disallowed_tools")
"""The contract fields a conformance case probes, one row each — `permission_mode` one per mode."""

PROMPT = "do the task"
"""What a conformance turn is prompted with unless a case names its own."""

STAGED_ROOT = "/staged/plugins"
"""Where a case says the builder staged the plugin tree; no case writes to it."""

STOP_ROW = "cooperative_stop"
"""The probe row a harness with ``cooperative_stop`` owes the totality gate. Not in `enforced_rows`."""

STOP_EVENTS: tuple[str, ...] = (
    "stream_opened",
    "attempt_started",
    "process_spawned",
    "stop_requested",
    "interrupt_sent",
    "reap_done",
    "process_exited",
    "attempt_ended",
)
"""The runner's events, in order, of a turn it stopped at a cap while the child still ran."""

ADAPTER_STOP_EVENTS: tuple[str, ...] = (
    "stream_opened",
    "attempt_started",
    "process_spawned",
    "stop_requested",
    "interrupt_sent",
    "reap_done",
    "attempt_ended",
    "process_exited",
)
"""The same, for an adapter harness: the stop keeps the adapter, and the runner's close ends it at turn 0."""

_DEFAULT_PATH = os.defpath
"""What a conformance environment starts from: the platform's own default, never the host's."""

_AUDIT_SETTLE_POLLS = 200
"""How many times `run_conformance` looks for the audit the child writes on its way out."""

_AUDIT_POLL_S = 0.01
"""How long it waits between looks. Two hundred of them is two seconds."""


@dataclass(frozen=True, slots=True)
class Audit:
    """What the fake child really received, read from the file it wrote.

    ``final`` says the child wrote this one on its way out, with everything it read on its
    ``stdin``. A ``False`` one was written before the body ran, after a ``stdin`` line, or by a
    signal handler, and its ``stdin`` is only what had arrived by then: a child killed with no
    handler (a Windows ``terminate``) leaves the one of its last line.
    """

    argv: tuple[str, ...]
    env: Mapping[str, str]
    cwd: str
    stdin: str
    config_files: Mapping[str, str]
    signals: tuple[str, ...]
    final: bool


@dataclass(frozen=True, slots=True)
class Conformance:
    """One conformance run: what the child saw, how the turn ended, and every line written.

    ``applied`` is what the run RECORDED the harness reported back, read off the fold rather than
    off the stream, so a probe about a value the CLI names at startup asserts the whole path.
    ``trajectory`` is the fold's own snapshot, which a case replays ``lines`` against to gate the
    live decode and the replay decode as one record (arch#rule-raw-stream-truth). ``requested`` is what
    the run asked for, which the replay asks for too.
    """

    audit: Audit | None
    attempt: AttemptResult
    lines: list[HarnessLine | RunnerLine]
    applied: Applied
    trajectory: Trajectory
    requested: Requested


class ContainerShapedEnvironment(LocalEnvironment):
    """A local environment that reports ``isolation="container"``, for a step's isolated branch.

    Only for a step that reads the isolation and then writes under the scratch directory. It
    must never run `HomeStep`, whose isolated branch writes to the container's `/root`.
    """

    @property
    def capabilities(self) -> EnvCapabilities:
        return replace(super().capabilities, isolation="container")


@contextlib.asynccontextmanager
async def conformance_environment(
    root: Path,
    *,
    task_id: str = "conformance",
    environ: Mapping[str, str] | None = None,
    driver: type[LocalEnvironment] = LocalEnvironment,
    harness: type[Harness] | None = None,
    adapter: AdapterFiles | None = None,
) -> AsyncGenerator[Environment]:
    """A started environment for one conformance case, stopped however the case ends.

    A harness package's own suite needs an `Environment` to launch into and names no driver to
    get one: this is the local one, over ``root``, carrying nothing of the host's own environment
    but a PATH and a HOME under it (on Windows also a USERPROFILE, the same home, which
    ``Path.expanduser`` reads), and whatever ``environ`` adds (a vendor step's own switches).
    ``driver`` is `ContainerShapedEnvironment` for a step's isolated branch. An adapter harness's
    case names ``harness``, whose adapter files the environment then carries; ``adapter`` names
    other files instead, such as a `write_fake_adapter` file.
    """
    home = str(root / "home")
    profile = {"USERPROFILE": home} if os.name == "nt" else {}
    environment = driver(
        EnvSpec(
            workspace=root / "workspace",
            preservation=PreservationMode.NONE,
            sandbox=SandboxConfig(),
            task_id=task_id,
            capture_ignore=frozenset(),
            environ={"PATH": _DEFAULT_PATH, "HOME": home, **profile, **(environ or {})},
            adapter=adapter if adapter is not None else adapter_files_of(harness) if harness is not None else None,
        )
    )
    await environment.start()
    try:
        yield environment
    finally:
        await environment.stop()


@dataclass(slots=True)
class HostSteps:
    """What a harness's `during` or `after` did through the `AdapterTurn` that `adapter_turn` made."""

    lines: list[tuple[HarnessSource, str]] = dataclasses.field(default_factory=list)
    """Each line it stored, as ``(src, text)``, in order. Nothing decodes them."""
    closes: int = 0
    """How many times it asked the adapter to close the turn's client."""


def adapter_turn(
    environment: Environment,
    spec: LaunchSpec,
    *,
    stopped: Callable[[], bool] = lambda: False,
    turn_timeout_s: float | None = None,
) -> tuple[AdapterTurn, HostSteps]:
    """An `AdapterTurn` over ``environment`` and ``spec`` with no adapter behind it, and what it records.

    For a harness's own test of its `during` or `after`; ``stopped`` is read at each access.
    """
    steps = HostSteps()

    def line(src: HarnessSource, text: str) -> None:
        steps.lines.append((src, text))

    async def close() -> None:
        steps.closes += 1

    turn = AdapterTurn(
        environment=environment, spec=spec, turn_timeout_s=turn_timeout_s, stopped=stopped, line=line, close=close
    )
    return turn, steps


def host_turn_request(
    launch_of: Callable[[LaunchSpec], AdapterLaunch],
    spec: LaunchSpec,
    *,
    fake_dir: Path | None = None,
    turn: int = 1,
    interrupt_seconds: float = 2.0,
) -> dict[str, Any]:
    """The turn request the host sends for ``spec``, with ``fake_dir`` first on PATH."""
    built = spec if fake_dir is None else replace(spec, path_prepend=(str(fake_dir), *spec.path_prepend))
    return turn_request(
        launch_of(built),
        built,
        turn=turn,
        attempt=1,
        nonce=f"nonce-{turn}",
        turn_timeout_s=None,
        interrupt_seconds=interrupt_seconds,
    )


def write_program(directory: Path, name: str, source: str) -> Path:
    """Write ``source`` as a Python program that this host runs by its name, and return its path.

    POSIX: ``directory/name``, a script whose shebang names the running interpreter. Windows:
    ``directory/<name>.exe``, distlib's console launcher, which runs ``directory/<name>-script.py``
    with the running interpreter; distlib must be installed (the ``dev`` extra).
    """
    directory.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        path = directory / name
        path.write_text(f"#!{sys.executable} -I\n" + source, encoding="utf-8", newline="\n")  # noqa: R02 reason: a generated test child is not a run-directory record docs/design/architecture.md#turn-runner
        path.chmod(0o755)
        return path
    script = directory / f"{name}-script.py"
    script.write_text(source, encoding="utf-8", newline="\n")  # noqa: R02 reason: a generated test child is not a run-directory record docs/design/architecture.md#turn-runner
    path = directory / f"{name}.exe"
    path.write_bytes(_launcher_bytes(script, sys.executable))  # noqa: R02 reason: a generated test child is not a run-directory record docs/design/architecture.md#turn-runner
    return path


def _launcher_name() -> str:
    """The distlib console launcher of this host, as distlib selects it for a 64-bit interpreter."""
    return "t64-arm.exe" if sysconfig.get_platform() == "win-arm64" else "t64.exe"


def _launcher_bytes(script: Path, interpreter: str) -> bytes:
    """distlib's layout of a Windows script: the launcher, a shebang, and a zip whose ``__main__`` runs ``script``.

    Raises:
        ModuleNotFoundError: distlib is not installed.
    """
    launcher = importlib.resources.files("distlib").joinpath(_launcher_name()).read_bytes()
    main = f"import runpy\nrunpy.run_path({str(script.absolute())!r}, run_name='__main__')\n"
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("__main__.py", main)
    return launcher + f'#!"{interpreter}" -I\n'.encode() + stream.getvalue()


def _replace_with_retry(
    source: str, target: str, attempts: int = SHARING_TRIES, pause_s: float = SHARING_PAUSE_SECONDS
) -> None:
    """`os.replace`, tried ``attempts`` times while a Windows reader holds ``target`` open; the last refusal raises."""
    for _ in range(attempts - 1):
        try:
            os.replace(source, target)  # noqa: PTH105, R02 reason: the fake child's own audit is not a run-directory record docs/design/architecture.md#turn-runner
            return
        except PermissionError:
            time.sleep(pause_s)
    os.replace(source, target)  # noqa: PTH105, R02 reason: the fake child's own audit is not a run-directory record docs/design/architecture.md#turn-runner


def write_fake_cli(
    directory: Path,
    name: str,
    *,
    body: str,
    version: str,
    version_exit: int = 0,
    version_flags: tuple[str, ...] = ("--version",),
) -> Path:
    """Write a fake CLI named ``name`` in ``directory`` through `write_program`, and return its path.

    ``body`` is Python source run inside the child, with ``write(line)``, ``read_line()``,
    ``record_stdin(text)`` and ``exit(code)`` in scope. The child answers an argv that holds any
    of ``version_flags`` with ``version`` before anything else, so a version probe never runs the
    body; ``version_exit`` is what that answer returns, because a CLI whose version call fails is
    a probe's own case. A kind whose probe sends another flag than ``--version`` names it here.

    It runs with the running interpreter, which is what a local environment resolves. POSIX:
    ``directory/name``. Windows: ``<name>.exe``; the returned path is the program's.
    """
    source = _TEMPLATE.format(
        version=repr(version),
        version_exit=repr(version_exit),
        version_flags=repr(version_flags),
        audit_name=repr(AUDIT_NAME),
        config_var=repr(CONFIG_FILES_VAR),
        sharing_tries=repr(SHARING_TRIES),
        sharing_pause=repr(SHARING_PAUSE_SECONDS),
        replace_with_retry=inspect.getsource(_replace_with_retry),
        body=textwrap.indent(textwrap.dedent(body).strip("\n") or "pass", " " * 8),
    )
    return write_program(directory, name, source)


def read_audit(directory: Path) -> Audit:
    """The audit the fake child in ``directory`` wrote.

    The child rewrites the file as it goes and replaces it atomically, so a read that races the
    rewrite returns one whole document — the one that was there when the read opened it.

    Raises:
        FileNotFoundError: the child never ran, so there is nothing to assert against.
    """
    payload = json.loads((directory / AUDIT_NAME).read_text(encoding="utf-8"))
    return Audit(
        argv=tuple(payload["argv"]),
        env=dict(payload["env"]),
        cwd=str(payload["cwd"]),
        stdin=str(payload["stdin"]),
        config_files=dict(payload["config_files"]),
        signals=tuple(payload["signals"]),
        final=bool(payload["final"]),
    )


async def _final_audit(directory: Path) -> Audit | None:
    """The child's last audit, waited for. ``None`` when it spawned nothing.

    A turn ends on the line the harness wrote, not on the child's exit: a child a vendor SDK spawned is
    still unwinding into its own last write when `run_turn` returns, and the audit on disk may
    still be an earlier one, which holds no ``stdin`` read after it. The wait is bounded, so a
    child that was killed hard never holds the case up: what it left stands.
    """
    looks = 0
    while True:
        audit = read_audit(directory) if (directory / AUDIT_NAME).exists() else None
        looks += 1
        if audit is None or audit.final or looks >= _AUDIT_SETTLE_POLLS:
            return audit
        await asyncio.sleep(_AUDIT_POLL_S)


async def run_conformance(
    harness: Harness,
    spec: LaunchSpec,
    *,
    env: Environment,
    fake_dir: Path,
    budgets: RunnerBudgets,
    armed: Sequence[LiveVerdict] = (),
    limits: RunLimits | None = None,
) -> Conformance:
    """Run one turn of ``harness`` with ``fake_dir`` first on PATH, and collect what happened.

    An adapter harness may name its fake in its own launch data — an absolute path the test
    wrote — so ``fake_dir`` is still first on PATH and still holds the audit, but it need not
    hold the binary: nothing resolves that spawn through PATH.

    The audit is ``None`` when the harness spawned nothing, which is what the agentless kind
    does, and otherwise it is the one the child wrote on its way out, waited for. The turn never
    raises: its outcome is on the returned `AttemptResult`. It is one attempt: a retry would launch
    the child again and overwrite the audit the case asserts against, and the table's own waits
    are seconds long.
    """
    lines: list[HarnessLine | RunnerLine] = []
    probed = replace(spec, path_prepend=(str(fake_dir), *spec.path_prepend))
    requested = Requested(model=type(harness).effective_model(spec.config, spec.route, spec.harness_settings))
    runner = TurnRunner(
        harness,
        env,
        requested=requested,
        contract=resolved_contract(type(harness), spec.config, spec.settings, spec.harness_settings),
        limits=limits,
        armed=armed,
        stream=lines.append,
        budgets=budgets,
        path_prepend=probed.path_prepend,
        retries=False,
    )
    attempt, trajectory = await runner.single(probed)
    audit = await _final_audit(fake_dir)
    totals = extension_of(trajectory.extra, TrajectoryExtension)
    applied = totals.applied if totals is not None else Applied()
    return Conformance(
        audit=audit, attempt=attempt, lines=lines, applied=applied, trajectory=trajectory, requested=requested
    )


def conformance_spec(
    config: BaseAgentConfig, *, workspace_cwd: str, home: str | None = None, **fields: Any
) -> LaunchSpec:
    """The spec of one conformance turn: ``PROMPT``, no route, no plugin, no session.

    ``fields`` sets any other `LaunchSpec` field, or overrides one of these defaults.
    """
    defaults: dict[str, Any] = {"prompt": PROMPT, "settings": Settings()}
    return LaunchSpec(config=config, workspace_cwd=workspace_cwd, home=home, **(defaults | fields))


def judge_spec(agent: BaseAgentConfig, *, workspace_cwd: str) -> LaunchSpec:
    """The agent judge's own launch for ``agent``: the floor the judge forces on the config, and its verdict tool."""
    load_harnesses()
    criterion = AgentJudgeCriterion(description="judged", prompt="grade", include_reference=False, agent=agent)
    config = judge_agent_config(criterion, system_prompt=SYSTEM_PROMPT)
    tools = (verdict_tool(VerdictCapture()),)
    return conformance_spec(config, workspace_cwd=workspace_cwd, prompt="grade", in_process_tools=tools)


def require_audit(result: Conformance) -> Audit:
    """The audit the fake child wrote.

    Raises:
        AssertionError: the run spawned no child, so there is nothing to assert against.
    """
    if result.audit is None:
        raise AssertionError("the fake CLI never ran, so it wrote no audit")
    return result.audit


def assert_replays_to_the_stored_trajectory(result: Conformance, harness: Replayable, *, prompt: str = PROMPT) -> None:
    """A replay of the run's own lines through ``harness`` is the trajectory the run folded.

    The gate a recorded-stream suite cannot be: a defect that lives only on the live side, such
    as state buffered across a flush or a fact the runner latched that no line names, survives a
    file replayed twice (arch#rule-raw-stream-truth). ``harness`` is a fresh instance, as a replay's is.
    It replays under the contract that the run recorded, as `aggregate --rederive` does.

    Raises:
        AssertionError: the two records differ, naming the top-level fields that do.
    """
    lines = [line.model_dump_json() for line in result.lines]
    recorded = extension_of(result.trajectory.extra, TrajectoryExtension)
    contract = recorded.harness.contract if recorded is not None else None
    replayed = replay(lines, harness, contract=contract, requested=result.requested, prompt=prompt).model_dump()
    stored = result.trajectory.model_dump()
    if replayed != stored:
        differing = sorted(key for key in stored.keys() | replayed.keys() if stored.get(key) != replayed.get(key))
        raise AssertionError(f"the replay is not the trajectory the run stored: {differing} differ")


def enforced_rows(contract: HarnessContract) -> set[str]:
    """One row per contract field this harness enforces, and one per permission mode it names."""
    rows: set[str] = set()
    for field in ENFORCED_FIELDS:
        if getattr(contract, field) is not Enforcement.ENFORCED:
            continue
        if field == "permission_mode":
            rows |= {f"permission_mode={mode.value}" for mode in contract.permission_modes or ()}
        else:
            rows.add(field)
    return rows


def assert_every_enforced_row_probed(contract: HarnessContract, probes: Mapping[str, object]) -> None:
    """The probe set covers the contract's rows exactly: nothing missing, nothing extra.

    The rows are `enforced_rows`, plus `STOP_ROW` when the contract has ``cooperative_stop``.

    Raises:
        AssertionError: a row has no probe, or a probe names a row the contract does not enforce.
    """
    expected = enforced_rows(contract) | ({STOP_ROW} if contract.cooperative_stop else set())
    found = set(probes)
    if found != expected:
        raise AssertionError(
            f"the probes do not match the contract's enforced rows: missing {sorted(expected - found)}, "
            + f"extra {sorted(found - expected)}"
        )


def assert_the_turn_stopped(
    result: Conformance, *, outcome: StopOutcome = Outcome.TOOL_CALL_CAP, tool_calls: int = 1
) -> None:
    """The runner stopped the turn with ``outcome`` after ``tool_calls`` calls, and wrote that it asked.

    It checks the part of a stop that no arm changes: the ``attempt_ended`` fields, and one
    ``stop_requested`` line before the ``attempt_ended`` line. That the child took the stop is the
    plugin's own check (a signal in the audit, a request on the wire).

    Raises:
        AssertionError: the turn did not stop so, or the lines do not record the request before the end.
    """
    ended = result.attempt.line
    if (ended.outcome, ended.tool_calls) != (outcome, tool_calls):
        calls = "call" if tool_calls == 1 else "calls"
        got = f"{ended.outcome.value} after {ended.tool_calls}"
        raise AssertionError(f"expected the attempt ended {outcome.value} after {tool_calls} tool {calls}, got {got}")
    stops = [index for index, line in enumerate(result.lines) if isinstance(line, StopRequested)]
    ends = [index for index, line in enumerate(result.lines) if isinstance(line, AttemptEnded)]
    if len(stops) != 1 or len(ends) != 1:
        raise AssertionError(
            f"expected one stop_requested and one attempt_ended line, got {len(stops)} and {len(ends)}"
        )
    if stops[0] > ends[0]:
        raise AssertionError("the stop_requested line must come before the attempt_ended line")


type Probe = Callable[[Path], Awaitable[None]]
"""One case run in its own ``tmp_path``; it raises `AssertionError` when the harness fails it."""


@dataclass(frozen=True, slots=True, kw_only=True)
class ReplayCase:
    """One turn whose live fold and replay must be one record, and how that turn must end.

    ``body`` and ``options`` (config fields, or anything else the kit's ``run`` takes) go to
    ``run`` as they are; a ``None`` body is its default.
    """

    outcome: AttemptOutcome
    body: object = None
    limits: RunLimits | None = None
    options: Mapping[str, Any] = MappingProxyType({})


@dataclass(frozen=True, slots=True, kw_only=True)
class BelowRange:
    """A ``--version`` ``answer`` the probe must refuse, and the ``minimum`` the refusal must name.

    The refusal must also name the answer's dotted number, or the whole answer if it holds none.
    """

    answer: str
    minimum: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ConformanceKit:
    """One harness's side of the scenarios every harness suite runs (`conformance_scenarios`).

    ``run(tmp_path, **options)`` is one turn against the harness's fake child; it takes ``body``,
    ``limits``, any config field and, when ``below_range`` is set, ``version``. ``probes`` is one
    probe per enforced row and ``unstaged`` the other half of ``plugin_skills``.
    ``recorded_version`` is what the header must carry after the default fake answered;
    ``below_range`` is the answer the probe must refuse, ``None`` when nothing asks the binary.
    ``session`` reads the session id the record must carry off the audit. ``harness`` makes the
    fresh instance a replay decodes with.
    """

    contract: HarnessContract
    run: Callable[..., Awaitable[Conformance]]
    harness: Callable[[], Replayable]
    probes: Mapping[str, Probe]
    unstaged: Probe | None = None
    recorded_version: str
    below_range: BelowRange | None = None
    session: Callable[[Audit], str] | None = None
    replays: Mapping[str, ReplayCase] = MappingProxyType({})


def conformance_scenarios(kit: ConformanceKit) -> dict[str, Probe]:
    """Every shared scenario for ``kit``, by a stable name a suite parametrizes over.

    The names depend only on the kit's keys and on which optional fields are set, so a suite may
    parametrize over a module-level kit.
    """
    scenarios: dict[str, Probe] = {"rows are probed": lambda _: _rows_are_probed(kit)}
    scenarios |= {f"row {row}": probe for row, probe in kit.probes.items()}
    if kit.unstaged is not None:
        scenarios["nothing staged"] = kit.unstaged
    if (session := kit.session) is not None:
        scenarios["the turn completes"] = lambda root: _the_turn_completes(kit, session, root)
    scenarios["the header carries the version"] = lambda root: _the_header_carries_the_version(kit, root)
    if (below := kit.below_range) is not None:
        scenarios["a version below the range is refused"] = lambda root: _below_the_range(kit, below, root)
    scenarios |= {f"replay {name}": _replay(kit, case) for name, case in kit.replays.items()}
    return scenarios


async def _rows_are_probed(kit: ConformanceKit) -> None:
    assert_every_enforced_row_probed(kit.contract, kit.probes)
    if "plugin_skills" in kit.probes and kit.unstaged is None:
        raise AssertionError("plugin_skills is probed, but no unstaged case checks a run that staged nothing")


async def _the_turn_completes(kit: ConformanceKit, session: Callable[[Audit], str], root: Path) -> None:
    result = await kit.run(root)
    _assert_outcome(result, Outcome.COMPLETED)
    expected = session(require_audit(result))
    if result.trajectory.session_id != expected:
        raise AssertionError(f"expected the session {expected!r}, the record has {result.trajectory.session_id!r}")


async def _the_header_carries_the_version(kit: ConformanceKit, root: Path) -> None:
    opened = (await kit.run(root)).lines[0]
    if not isinstance(opened, StreamOpened) or opened.harness_version != kit.recorded_version:
        raise AssertionError(f"expected the header to carry {kit.recorded_version!r}, the first line is {opened!r}")


async def _below_the_range(kit: ConformanceKit, below: BelowRange, root: Path) -> None:
    try:
        await kit.run(root, version=below.answer)
    except HarnessVersionError as refusal:
        message = str(refusal)
    else:
        raise AssertionError(f"a binary answering {below.answer!r} was not refused")
    for named in (version_number(below.answer), below.minimum):
        if named not in message:
            raise AssertionError(f"the refusal does not name {named!r}: {message}")


def _replay(kit: ConformanceKit, case: ReplayCase) -> Probe:
    async def scenario(root: Path) -> None:
        options = dict(case.options) | ({"body": case.body} if case.body is not None else {})
        result = await kit.run(root, limits=case.limits, **options)
        _assert_outcome(result, case.outcome)
        assert_replays_to_the_stored_trajectory(result, kit.harness())

    return scenario


def _assert_outcome(result: Conformance, outcome: AttemptOutcome) -> None:
    if result.attempt.line.outcome is not outcome:
        raise AssertionError(f"expected the turn to end {outcome.value}, it ended {result.attempt.line.outcome.value}")


_TEMPLATE = '''\
"""A fake harness CLI generated by coder_eval.testing.conformance. Regenerated per case."""

import json
import os
import signal
import sys
import time

VERSION = {version}
VERSION_EXIT = {version_exit}
VERSION_FLAGS = {version_flags}
AUDIT = os.path.join(os.path.dirname(os.path.abspath(__file__)), {audit_name})
CONFIG_FILES_VAR = {config_var}
SHARING_TRIES = {sharing_tries}
SHARING_PAUSE_SECONDS = {sharing_pause}

_signals = []
_stdin = []


def write(line):
    """One line on stdout, unbuffered: a signal handler can call this while the body is inside it."""
    data = (line + "\\n").encode()
    while data:
        data = data[os.write(1, data):]


def read_line():
    """One line of stdin, recorded in the audit. None at EOF."""
    line = sys.stdin.readline()
    if not line:
        return None
    text = line.rstrip("\\n")
    record_stdin(text)
    return text


def record_stdin(text):
    _stdin.append(text)
    _audit()


def exit(code):
    raise SystemExit(code)


def _on_signal(number, frame):
    _signals.append(signal.Signals(number).name)
    _audit()
    raise SystemExit(128 + number)


def _files():
    found = {{}}
    for path in os.environ.get(CONFIG_FILES_VAR, "").split(os.pathsep):
        if not path:
            continue
        try:
            with open(path, encoding="utf-8") as handle:
                found[path] = handle.read()
        except OSError as exc:
            found[path] = "<unreadable: %r>" % (exc,)
    return found


{replace_with_retry}

def _audit(final=False):
    """Replace the audit whole: the host may be reading the last one as this one lands."""
    payload = {{
        "argv": sys.argv[1:],
        "env": dict(os.environ),
        "cwd": os.getcwd(),
        "stdin": "\\n".join(_stdin),
        "config_files": _files(),
        "signals": list(_signals),
        "final": final,
    }}
    part = AUDIT + ".part"
    with open(part, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(payload))
    _replace_with_retry(part, AUDIT)


def main():
    if any(flag in sys.argv[1:] for flag in VERSION_FLAGS):
        write(VERSION)
        return VERSION_EXIT
    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)
    _audit()
    try:
{body}
    finally:
        _audit(True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''
