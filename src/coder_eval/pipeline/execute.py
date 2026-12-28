"""The execute phase: probe, build, turns, reap and sweep; `post_run` after the grade (arch#pipeline-store).

`execute` takes a plan entry and the store and nothing of the grade: no criterion, reference or
task directory reaches it, so none can reach the agent's environment (arch#rule-grading-material-never). It writes
``stream.jsonl``, ``trajectory.json`` and ``execution.json`` through the store and hands the
still-running environment back, because the grade runs in it and the caller stops it.

Rationale: docs/adr/0012-the-grade-environment.md#post-run-runs-after
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, get_args

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.grade_env import post_run_after_grade
from coder_eval.env.protocol import BuildError, EnvError, Environment, HandOverError, SweepReport
from coder_eval.env.recorder import RecorderLog, recorder_log_path
from coder_eval.env.workspace import build_workspace, preserve, require_contract, require_task
from coder_eval.grading.registry import armed_verdicts
from coder_eval.harness.attempt import AttemptResult, RunnerBudgets
from coder_eval.harness.base import adapter_files_of
from coder_eval.harness.driver import DialogDriver, DialogGrader, DialogResult
from coder_eval.harness.launch import LaunchSpec, home_copies, launch_spec, requested_of
from coder_eval.harness.protocol import HarnessVersionError
from coder_eval.harness.registry import registry
from coder_eval.harness.runner import TurnRunner
from coder_eval.harness.simulator import ModelUserSimulator, ScriptedUser, UserSimulator, description_of
from coder_eval.kernel.cancel import finished
from coder_eval.kernel.cost_tag import CostTag
from coder_eval.kernel.errors import execution_error
from coder_eval.kernel.limits import Breach, breach_message
from coder_eval.kernel.llm.route import transport_for
from coder_eval.kernel.reducer import Sink
from coder_eval.kernel.retry import RETRY_POLICY
from coder_eval.kernel.timing import WallClock, utc_now
from coder_eval.pipeline.environments import (
    agent_credentials,
    environment_for,
    launch_credentials,
    withheld_credentials,
)
from coder_eval.pipeline.execute_records import ExecutionFacts, execution_record, joined_cost
from coder_eval.pipeline.run_layout import TASK_LOG
from coder_eval.pipeline.run_store import RunStore, current_replicate, replicate_log
from coder_eval.pipeline.session import Session
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.harness_contract import HarnessContract
from coder_eval.schema.inputs.limits import DEFAULT_STOP_EARLY_GATE_THRESHOLD
from coder_eval.schema.inputs.routing import LiteLLMRoute
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import (
    BudgetOutcome,
    Cost,
    ErrorCategory,
    FailureBoundary,
    Outcome,
    ReplicateKey,
    StopOutcome,
)
from coder_eval.schema.records.execution import (
    CommandResult,
    DialogInfo,
    ExecutionError,
    ExecutionRecord,
    WorkspaceInfo,
)
from coder_eval.schema.records.grade import Grade
from coder_eval.schema.records.plan import TaskPlan, plan_digest
from coder_eval.schema.records.stream import (
    AttemptEnded,
    AttemptStarted,
    HarnessLine,
    OutcomeEvent,
    Phase,
    PhaseEnded,
    PhaseStarted,
    RunnerLine,
)


logger = logging.getLogger(__name__)

NONCE_BYTES = 8

type SimulatorFactory = Callable[[TaskPlan, Session], UserSimulator]
type GraderFactory = Callable[[Environment, WorkspaceBuild, Callable[[], Trajectory]], DialogGrader]


@dataclass(frozen=True)
class ExecutedReplicate:
    """What the execute phase left: its records, and the environment the grade runs in.

    ``build`` and ``trajectory`` are ``None`` when the build failed, because no turn ran.
    ``trajectory`` alone is ``None`` when a dialog ended before its first agent turn. ``swept`` is
    the report of the sweep after the turns. It is ``None`` when that sweep did not run or no build
    exists, and then no grade may run in this environment.
    """

    execution: ExecutionRecord
    trajectory: Trajectory | None
    env: Environment
    build: WorkspaceBuild | None
    swept: SweepReport | None
    post_run: Callable[[], Coroutine[Any, Any, None]]
    """Run `post_run` once, after the grade, and write ``execution.json`` again with its results. A
    no-op when the build failed, when the task has no `post_run`, and on a second call."""


@dataclass(frozen=True)
class _TurnsEnded:
    outcome: Outcome
    error: ExecutionError | None
    dialog: DialogInfo | None = None


def model_simulator(task_plan: TaskPlan, session: Session) -> UserSimulator:
    """The user a dialog task runs against: its script, else a model on the plan's simulator route.

    Raises:
        ValueError: the task has no simulation block, or the plan has no simulator route.
        JudgeInfrastructureError: the simulator route is direct and this host has no ANTHROPIC_API_KEY.
    """
    task = require_task(task_plan)
    if task.simulation is not None and task.simulation.turns is not None:
        return ScriptedUser(task.simulation.turns)
    completion = transport_for(task_plan.routes.simulator, session.settings)
    if task.simulation is None or completion is None:
        raise ValueError(f"{task_plan.key.task_id}: no simulation block or no simulator route")
    return ModelUserSimulator(completion, task.simulation, description_of(task), task.initial_prompt)


async def execute(
    task_plan: TaskPlan,
    *,
    store: RunStore,
    session: Session,
    workspace_dir: Path | None = None,
    sinks: Sequence[Sink] = (),
    nonce_factory: Callable[[int], str] = secrets.token_hex,
    simulator_factory: SimulatorFactory = model_simulator,
    grader_for: GraderFactory | None = None,
    skill_trees: Path | None = None,
) -> ExecutedReplicate:
    """Run one replicate's execute phase and write its records.

    The caller grades, awaits ``executed.post_run()``, then finalizes and so stops ``env``.

    ``grader_for`` binds the grading material for a dialog's between-turn checks; the grade
    phase builds it, so this function never sees what it holds. It is handed the trajectory so
    far as a callable, so each check reads the turns that ended before it. ``skill_trees`` is the
    run's host directory of skill trees, which a docker environment mounts.

    Raises:
        BuildError: the entry did not resolve, names no agent, or records no contract.
        Exception: anything unexpected once the environment exists; it is stopped first.
    """
    key, environ = task_plan.key, session.host_environ
    task = require_task(task_plan)
    if task.agent is None:
        raise BuildError(f"the plan entry for {key} carries no agent block", boundary=FailureBoundary.TASK)
    contract = require_contract(task_plan)
    if task.simulated and grader_for is None:
        raise ValueError(f"{key.task_id} is a dialog task and nothing binds its grader")
    if (aside := store.set_aside(key)) is not None:
        logger.warning("%s held an unfinished execution; it is kept at %s", key, aside)
    with replicate_log(store, key, "task"):
        model = task_plan.effective_model
        _log_start(task_plan, model, environ)
        harness_cls = registry()[task_plan.harness.kind]
        env = environment_for(
            task_plan,
            environ=environ,
            workspace=workspace_dir or store.artifacts_dir(key),
            preservation=PreservationMode.DIRECT_WRITE if workspace_dir else task_plan.preservation,
            skill_trees=skill_trees,
            adapter=adapter_files_of(harness_cls),
            vendor_dir=harness_cls.vendor_dir(environ),
        )
        plan = store.read_plan()
        facts = ExecutionFacts(
            task_plan=task_plan,
            run_id=plan.run_id,
            plan_digest=plan_digest(plan),
            env=env,
            harness=harness_cls(),
            requested=requested_of(task.agent, task_plan.staged_plugins, model=model),
            nonce=nonce_factory(NONCE_BYTES) if isinstance(task_plan.routes.agent, LiteLLMRoute) else None,
            log_file=store.task_log_path(key),
            withheld=withheld_credentials(task_plan, environ),
        )
        try:
            return await _Execution(facts, task, contract, store=store, session=session).run(
                sinks=sinks, simulator_factory=simulator_factory, grader_for=grader_for
            )
        except BaseException:
            kept = task_plan.preservation if workspace_dir is None else None
            await finished(finalize(env, key, store=store, preservation=kept, keep=None))
            raise


class _Execution:
    """One replicate's execute phase, in order. Built and run once by `execute`."""

    def __init__(
        self,
        facts: ExecutionFacts,
        task: TaskDefinition,
        contract: HarnessContract,
        *,
        store: RunStore,
        session: Session,
    ) -> None:
        self._facts = facts
        self._task = task
        self._contract = contract
        self._store = store
        self._session = session
        self._lines: list[RunnerLine] = []
        self._post_run_done = False
        self._trajectory: Trajectory | None = None
        self._cost: Cost | None = None

    async def run(
        self,
        *,
        sinks: Sequence[Sink],
        simulator_factory: SimulatorFactory,
        grader_for: GraderFactory | None,
    ) -> ExecutedReplicate:
        facts, task = self._facts, self._task
        env, limits = facts.env, task.run_limits
        await env.start()
        runner = TurnRunner(
            facts.harness,
            env,
            requested=facts.requested,
            contract=self._contract,
            limits=task.run_limits,
            armed=armed_verdicts(task),
            gate_threshold=limits.stop_early_gate_threshold if limits else DEFAULT_STOP_EARLY_GATE_THRESHOLD,
            stream=self._sink,
            budgets=RunnerBudgets(turn_timeout_s=_seconds(limits.turn_timeout if limits else None)),
            sinks=sinks,
            recorder=RecorderLog(env, recorder_log_path(env.scratch_root)) if task.sandbox.record_cli else None,
            trust_reported_cost=facts.nonce is None,
            task_timeout_s=_seconds(limits.task_timeout if limits else None),
        )
        try:
            facts.version = await runner.open()
        except HarnessVersionError as exc:
            facts.version = runner.version
            return self._build_failed(exc)
        self._started("build")
        try:
            build = await build_workspace(
                env,
                facts.task_plan,
                host_home=self._session.host_home,
                home_files=home_copies(
                    self._contract,
                    facts.task_plan.routes.agent,
                    launch_credentials(facts.task_plan, self._session.host_environ),
                    no_mount=self._session.settings.no_claude_mount,
                ),
            )
            await env.hand_over(build)
        except BuildError as exc:
            self._ended("build", exc.results)
            return self._build_failed(exc)
        self._ended("build", build.pre_run)
        facts.build = build
        self._started("turns")
        try:
            turns = await self._turns(runner, build, simulator_factory, grader_for)
        finally:
            await runner.close()
        ended = await self._probed(turns)
        self._ended("turns")
        swept = await self._swept(env)
        self._sink(
            OutcomeEvent(
                t=utc_now(),
                turn=0,
                attempt=0,
                outcome=ended.outcome,
                error=ended.error,
                model_turns=runner.monitor.model_turns if self._contract.counts_model_turns else None,
                dialog=ended.dialog,
                workspace=WorkspaceInfo(path=str(build.root), plugin_root=build.plugin_root),
            )
        )
        trajectory, cost = await self._priced(runner, ended)
        self._trajectory, self._cost = trajectory, cost
        execution = execution_record(self._lines, facts, cost=cost, trajectory=trajectory)
        if trajectory is not None:
            self._store.write_trajectory(facts.task_plan.key, trajectory)
        self._store.write_execution(facts.task_plan.key, execution)
        return ExecutedReplicate(
            execution=execution, trajectory=trajectory, env=env, build=build, swept=swept, post_run=self.post_run
        )

    async def _priced(self, runner: TurnRunner, ended: _TurnsEnded) -> tuple[Trajectory | None, Cost | None]:
        """The trajectory and its cost, or neither when a dialog ended before its first agent turn."""
        if ended.dialog is not None and ended.dialog.total_turns == 0:
            return None, None
        facts = self._facts
        return await joined_cost(
            runner.reducer.snapshot(),
            run_id=facts.run_id,
            key=facts.task_plan.key,
            nonce=facts.nonce,
            settings=self._session.settings,
        )

    def _sink(self, line: HarnessLine | RunnerLine) -> None:
        """Every line to the store; the runner's own also kept for the fold."""
        if not isinstance(line, HarnessLine):
            self._lines.append(line)
        self._store.append_stream_line(self._facts.task_plan.key, line)

    def _started(self, phase: Phase) -> None:
        self._sink(PhaseStarted(t=utc_now(), turn=0, attempt=0, phase=phase))

    def _ended(self, phase: Phase, commands: Sequence[CommandResult] = ()) -> None:
        self._sink(PhaseEnded(t=utc_now(), turn=0, attempt=0, phase=phase, commands=list(commands)))

    async def _turns(
        self,
        runner: TurnRunner,
        build: WorkspaceBuild,
        simulator_factory: SimulatorFactory,
        grader_for: GraderFactory | None,
    ) -> _TurnsEnded:
        facts, task = self._facts, self._task
        task_plan, nonce = facts.task_plan, facts.nonce
        credentials = launch_credentials(task_plan, self._session.host_environ)

        def spec_for(prompt: str, session: str | None, turn: int, *, dialog: bool = False) -> LaunchSpec:
            return launch_spec(
                task_plan,
                build,
                prompt=prompt,
                settings=self._session.settings,
                harness_settings=self._session.harness_settings.get(task_plan.harness.kind),
                isolation=facts.env.capabilities.isolation,
                session=session,
                cost_tag=CostTag(facts.run_id, task_plan.key, nonce, turn, 1) if nonce else None,
                withheld=facts.withheld,
                credentials=credentials,
                dialog=dialog,
            )

        simulation = task.simulation
        if simulation is None or not simulation.enabled or grader_for is None:
            result = await runner.run_turn(spec_for(task.initial_prompt or "", None, 1))
            return _ended_by(result, runner.monitor.breach, delay_s=self._delay_before(result.line))
        driver = DialogDriver(
            runner,
            simulator_factory(task_plan, self._session),
            grader_for(facts.env, build, runner.reducer.snapshot),
            simulation,
            initial_prompt=task.initial_prompt,
            trial_index=task_plan.key.replicate,
            n_trials=simulation.n_trials,
            clock=WallClock(),
        )
        try:
            dialog = await driver.run(partial(spec_for, dialog=True))
        except HandOverError as exc:
            error = execution_error(outcome=Outcome.CRASHED, message=str(exc), boundary=exc.boundary, exception=exc)
            return _TurnsEnded(Outcome.CRASHED, error)
        if dialog.dialog.total_turns == 0 and dialog.dialog.stop_reason == "stop_token":
            return _TurnsEnded(Outcome.ENDED_BEFORE_FIRST_TURN, None, dialog.dialog)
        crash = _framework_crash(dialog)
        if crash is not None:
            return _TurnsEnded(Outcome.CRASHED, crash, dialog.dialog)
        result = dialog.attempts[-1]
        last = _ended_by(result, runner.monitor.breach, delay_s=self._delay_before(result.line))
        return _TurnsEnded(last.outcome, last.error, dialog.dialog)

    def _delay_before(self, ended: AttemptEnded) -> float | None:
        """What the runner waited before the attempt that ``ended`` closed: ``None`` on a first attempt or with
        no start line, ``0.0`` for a retry that did not wait."""
        started = [
            line.delay_s
            for line in self._lines
            if isinstance(line, AttemptStarted) and (line.turn, line.attempt) == (ended.turn, ended.attempt)
        ]
        return started[-1] if started else None

    async def _probed(self, ended: _TurnsEnded) -> _TurnsEnded:
        """A crash in an environment that has stopped, or does not answer, is the sandbox's
        failure."""
        if ended.outcome is not Outcome.CRASHED or ended.error is None or await self._facts.env.healthy():
            return ended
        error = ended.error.model_copy(update={"boundary": FailureBoundary.SANDBOX})
        return _TurnsEnded(ended.outcome, error, ended.dialog)

    async def _swept(self, env: Environment) -> SweepReport | None:
        """The post-turn sweep's report, or ``None`` when it did not run; the records are kept either way."""
        try:
            return await env.sweep()
        except EnvError as exc:
            logger.warning(
                "%s: the sweep did not run (%s); it is not graded in this environment",
                self._facts.task_plan.key,
                exc,
            )
            return None

    async def post_run(self) -> None:
        """`ExecutedReplicate.post_run`: `post_run` after the grade, a sweep, then ``execution.json`` again."""
        facts, build = self._facts, self._facts.build
        if build is None or self._post_run_done or not self._task.post_run:
            return
        self._post_run_done = True
        with replicate_log(self._store, facts.task_plan.key, "task"):
            self._started("post_run")
            await post_run_after_grade(facts.env, build, facts.task_plan)
            self._ended("post_run", build.post_run)
            await self._swept(facts.env)
            execution = execution_record(self._lines, facts, cost=self._cost, trajectory=self._trajectory)
            self._store.write_execution(facts.task_plan.key, execution)

    def _build_failed(self, exc: BuildError | HarnessVersionError) -> ExecutedReplicate:
        """``BUILD_FAILED``: the execution record alone, because no turn ran to fold a trajectory from."""
        boundary = exc.boundary if isinstance(exc, BuildError) else FailureBoundary.SANDBOX
        error = execution_error(
            outcome=Outcome.BUILD_FAILED, message=str(exc), boundary=boundary, component="build", exception=exc
        )
        self._sink(OutcomeEvent(t=utc_now(), turn=0, attempt=0, outcome=Outcome.BUILD_FAILED, error=error))
        execution = execution_record(self._lines, self._facts, cost=None, trajectory=None)
        self._store.write_execution(self._facts.task_plan.key, execution)
        return ExecutedReplicate(
            execution=execution, trajectory=None, env=self._facts.env, build=None, swept=None, post_run=self.post_run
        )


REQUESTED_STOPS: frozenset[Outcome] = frozenset(get_args(StopOutcome)) - frozenset(get_args(BudgetOutcome))
"""Stops the run asked for. The harness's reaction to that interrupt is no error, as 0.12.7
recorded none; a budget stop still names its budget."""


def _ended_by(result: AttemptResult, breach: Breach | None, *, delay_s: float | None) -> _TurnsEnded:
    """How the phase ended when this attempt was its last: the attempt's own outcome.

    A budget stop names the budget and its numbers, as 0.12.7's message did. Only a crash
    carries the attempt's kind: a timeout or a budget stop was the runner's own act. Only a crash
    can be retryable: its kind's row of the retry table allows a retry, with no kind read as
    ``AGENT_CRASH`` as the runner reads it. ``delay_s`` is what the runner waited before this attempt.
    """
    ended = result.line
    outcome = ended.outcome
    if outcome is Outcome.COMPLETED or outcome in REQUESTED_STOPS:
        return _TurnsEnded(outcome, None)
    if outcome in get_args(BudgetOutcome) and breach is not None:
        message = breach_message(breach, turn=ended.turn)
    elif ended.error:
        message = ended.error
    else:
        message = f"the turn ended {outcome.value.lower()}"
    crashed = outcome is Outcome.CRASHED
    kind, boundary = (result.error_kind, result.error_boundary) if crashed else (None, None)
    error = execution_error(
        outcome=outcome,
        message=message,
        kind=kind,
        boundary=boundary,
        attempt=ended.attempt,
        retryable=crashed and RETRY_POLICY[kind or ErrorCategory.AGENT_CRASH].max_retries > 0,
        retry_delay_seconds=delay_s,
    )
    return _TurnsEnded(outcome, error)


def _framework_crash(dialog: DialogResult) -> ExecutionError | None:
    """The FRAMEWORK error of a dialog that its simulator or its between-turn grader cut short."""
    info = dialog.dialog
    if info.total_turns == 0:
        component = "simulator"
        message = f"the user simulator ended the dialog before the first agent turn (stop_reason={info.stop_reason})"
    elif info.simulator_failures:
        component, message = "simulator", f"the user simulator failed after {info.total_turns} agent turn(s)"
    elif dialog.grader_failed:
        component, message = "grader", f"the between-turn grader failed after {info.total_turns} agent turn(s)"
    else:
        return None
    if dialog.simulator_failure is not None:
        message += f": {dialog.simulator_failure}"
    return execution_error(
        outcome=Outcome.CRASHED,
        message=f"{message}; see {TASK_LOG}",
        boundary=FailureBoundary.FRAMEWORK,
        component=component,
    )


def _log_start(task_plan: TaskPlan, model: str | None, environ: Mapping[str, str]) -> None:
    """The start line: the harness, the model, the driver, the route and the name of the credential
    the agent's launch carries. ``auth none`` only on a direct route where no declared name is set; a
    harness that reads no route may authenticate with a task secret, so it then gets no auth part."""
    route = task_plan.routes.agent.kind if task_plan.routes.agent is not None else "none"
    credentials = agent_credentials(task_plan, environ)
    if credentials:
        auth = f", auth {credentials[0]}"
    elif credentials is not None and task_plan.routes.agent is not None:
        auth = ", auth none"
    else:
        auth = ""
    logger.info(
        "executing on %s (model %s, driver %s, route %s%s)",
        task_plan.harness.kind,
        model or "the harness default",
        task_plan.driver,
        route,
        auth,
    )


def _seconds(limit: int | None) -> float | None:
    return float(limit) if limit is not None else None


async def finalize(
    env: Environment,
    key: ReplicateKey,
    *,
    store: RunStore,
    preservation: PreservationMode | None,
    keep: frozenset[str] | None,
) -> None:
    """Keep the workspace as ``preservation`` says, and stop ``env``. Never raises.

    Every exit of a replicate ends here — a finished one, a failed one, a cancelled one — so a
    ``MOVE_ON_WRITE`` workspace lands in ``artifacts/`` rather than in the temp directory it was
    built in. ``None`` keeps nothing: ``--workspace-dir`` and an in-place grade are the operator's
    own directory, and a detached grade's copy of ``artifacts/`` is removed by its caller.
    ``keep`` is `preserve`'s: the root trees the prune spares, or ``None`` for no prune when no
    grade was recorded. A workspace that is not on this host yet (a
    `working_dir` container) reaches it when the environment stops, so it is stopped first and
    then kept; any other is kept first. A failure is logged rather than raised: it would replace
    the exception already propagating.
    """
    if preservation is not None and env.host_workspace is None:
        await _stop(env, key)
        await _preserve(env, key, store=store, preservation=preservation, keep=keep)
        return
    if preservation is not None:
        await _preserve(env, key, store=store, preservation=preservation, keep=keep)
    await _stop(env, key)


type Kept = Callable[[Grade | None], tuple[PreservationMode | None, frozenset[str] | None]]
"""What `graded_and_finalized` keeps: `finalize`'s ``preservation`` and ``keep`` for the grade it got
(``None`` when no grade was appended)."""


async def graded_and_finalized(
    grading: Coroutine[Any, Any, Grade | None],
    env: Environment,
    key: ReplicateKey,
    *,
    store: RunStore,
    kept: Kept,
) -> Grade | None:
    """Await ``grading``, then finalize ``env`` whatever happened, with what ``kept`` maps the grade to.

    The finalize runs under `finished`, so a cancel waits for it. An exception or a cancel of the
    grade propagates after the finalize, which then got ``kept(None)``. ``kept`` must not raise.
    """
    graded: Grade | None = None
    try:
        graded = await grading
        return graded
    finally:
        preservation, keep = kept(graded)
        await finished(finalize(env, key, store=store, preservation=preservation, keep=keep))


async def _preserve(
    env: Environment,
    key: ReplicateKey,
    *,
    store: RunStore,
    preservation: PreservationMode,
    keep: frozenset[str] | None,
) -> None:
    try:
        path = await preserve(env, mode=preservation, artifacts=store.artifacts_dir(key), keep=keep)
    except Exception:
        logger.exception("the workspace of %s could not be preserved", key)
        return
    if path is not None:
        token = current_replicate.set(key)
        try:
            logger.info("the workspace is kept at %s", path)
        finally:
            current_replicate.reset(token)


async def _stop(env: Environment, key: ReplicateKey) -> None:
    try:
        await env.stop()
    except Exception:
        logger.exception("stopping the environment of %s failed", key)
