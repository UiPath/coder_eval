"""One old ``task.json`` into its :class:`ExecutionRecord`.

The execution half of the legacy reader: how the agent phase ended, where it ran, what the
harness reported about itself, and the per-phase facts the old record kept beside the turns.
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from coder_eval.pipeline.legacy.compat_values import MAX_TURNS_EXHAUSTED, OLD_USAGE_KEYS, PACKAGE_KEYS, VERSION_KEYS
from coder_eval.schema.inputs.harness_contract import HarnessContract
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records import views
from coder_eval.schema.records.common import Cost, ErrorCategory, Outcome, ReplicateKey, Usage, ms
from coder_eval.schema.records.execution import (
    CommandResult,
    DialogInfo,
    DialogStopReason,
    EarlyStopInfo,
    EnvironmentInfo,
    ExecutionError,
    ExecutionRecord,
    PhaseTiming,
    PlanRef,
    Versions,
    WorkspaceInfo,
    identity_of,
)
from coder_eval.schema.records.extension import Applied, HarnessInfo, Requested


ROUTE_KEYS = ("api_routing", "eval_routing", "simulator_routing")

TYPED_ENVIRONMENT_KEYS = frozenset(
    {
        *VERSION_KEYS,
        *PACKAGE_KEYS,
        *ROUTE_KEYS,
        "tool_plugins",
        "harness_contract",
        "system_prompt_semantics",
        "installed_tools",
    }
)

_OUTCOME_BY_STATUS: dict[str, Outcome] = {
    "ERROR": Outcome.CRASHED,
    "TIMEOUT": Outcome.TIMEOUT,
    "BUILD_FAILED": Outcome.BUILD_FAILED,
    "TOKEN_BUDGET_EXCEEDED": Outcome.TOKEN_BUDGET,
    "COST_BUDGET_EXCEEDED": Outcome.COST_BUDGET,
    "TOOL_CALLS_EXHAUSTED": Outcome.TOOL_CALL_CAP,
    MAX_TURNS_EXHAUSTED: Outcome.MODEL_TURN_CAP,
}

_DIALOG_STOP_BY_OLD_REASON: dict[str, DialogStopReason] = {
    "script_exhausted": "max_turns",
}


def contract(environment: dict[str, Any]) -> HarnessContract | None:
    """The recorded contract, when it still fits today's model. See :func:`contract_reported`."""
    recorded = environment.get("harness_contract")
    if not recorded:
        return None
    try:
        return HarnessContract.model_validate(recorded)
    except ValidationError:
        return None


def contract_reported(environment: dict[str, Any]) -> dict[str, Any] | None:
    """The contract dump exactly as the old run wrote it.

    A recorded contract is a fact of that run, and its shape is that run's, not today's: among
    the parity replicates two predate ``timing_basis`` (so they do not validate at all) and two
    more predate ``reports_cost`` (so they validate but carry fewer keys than the model emits).
    Keeping the dump makes the projection lossless without repairing it with a value nobody
    measured; :func:`contract` still types what it can.
    """
    return environment.get("harness_contract") or None


def usage_of(usage: dict[str, Any] | None) -> Usage:
    """The old ``TokenUsage`` dump into the five buckets. An absent bucket stays ``None``."""
    if not usage:
        return Usage()
    return Usage(**{bucket: usage.get(old) for bucket, old in OLD_USAGE_KEYS.items()})


def agent_cost(record: dict[str, Any]) -> Cost:
    """0.12.7's ``_cost_complete``: a timeout lost an in-flight turn, and a turn that
    burned tokens the rate card could not price leaves the total a floor."""
    usage = record.get("total_token_usage") or {}
    price = usage.get("total_cost_usd")
    complete = record.get("final_status") != "TIMEOUT" and all(
        turn_usage.get("total_cost_usd") is not None
        for turn in record.get("iterations") or []
        if (turn_usage := turn.get("token_usage")) and any(turn_usage.get(old) for old in OLD_USAGE_KEYS.values())
    )
    return Cost(usd=price, source="rate_card" if price is not None else "none", complete=complete)


def execution_record(
    record: dict[str, Any],
    *,
    row: dict[str, Any],
    key: ReplicateKey,
    run_id: str,
    environment: dict[str, Any],
    task: TaskDefinition | None,
) -> ExecutionRecord:
    simulation = record.get("simulation")
    return ExecutionRecord(
        identity=identity_of(key, run_id=run_id, task=task),
        plan_ref=PlanRef(task_key=key, plan_digest=""),
        outcome=_outcome(record),
        error=_error(record),
        log_tail=record.get("error_log_tail"),
        started_at=record.get("started_at"),
        ended_at=record.get("completed_at"),
        timing=PhaseTiming(setup_ms=record.get("setup_ms"), total_ms=ms(record.get("duration_seconds"))),
        environment=_environment(record, environment=environment),
        harness=_harness(record, environment=environment),
        pre_run=[_command_result(item) for item in record.get("pre_run_results") or []],
        post_run=[_command_result(item) for item in record.get("post_run_results") or []],
        early_stop=EarlyStopInfo.model_validate(record["early_stop"]) if record.get("early_stop") else None,
        dialog=_dialog(simulation, row=row) if simulation else None,
        model_turns=_model_turns(record, row),
        workspace=WorkspaceInfo(path=record["sandbox_path"]) if record.get("sandbox_path") else None,
        usage=usage_of(record.get("total_token_usage")),
        cost=agent_cost(record),
    )


def _model_turns(record: dict[str, Any], row: dict[str, Any]) -> int | None:
    """The monitor's main-thread turn count, from the record or from the row that survives it.

    The captured replicates predate the field on both surfaces, but the row's
    ``expected_turns_overage`` is ``[model_turns, target]``, so the count is recoverable there.
    """
    if (counted := record.get("model_turns")) is not None:
        return counted
    overage = row.get("expected_turns_overage")
    return overage[0] if isinstance(overage, list) and overage else None


def _outcome(record: dict[str, Any]) -> Outcome:
    """First match wins: an execution-fact status, then a cap, an early stop, else completed."""
    status = record.get("final_status")
    if (outcome := _OUTCOME_BY_STATUS.get(str(status))) is not None:
        return outcome
    for outcome, flag in views.CAP_FLAGS.items():
        if record.get(flag):
            return outcome
    return Outcome.STOPPED_EARLY if record.get("early_stop") else Outcome.COMPLETED


def _error(record: dict[str, Any]) -> ExecutionError | None:
    details = record.get("error_details") or {}
    message = details.get("error_message") or record.get("error_message")
    if not message and not details:
        return None
    stack_trace = details.get("stack_trace")
    return ExecutionError(
        category=ErrorCategory(details["error_category"]) if details.get("error_category") else None,
        message=message or "",
        retryable=bool(details.get("is_retryable")),
        component=details.get("component"),
        attempt=details.get("attempt_number"),
        exception_type=_exception_type(stack_trace),
        stack_trace=stack_trace,
        stdout_tail=details.get("agent_stdout"),
        stderr_tail=details.get("agent_stderr"),
        error_tip=details.get("error_tip"),
        retry_delay_seconds=details.get("retry_delay_seconds"),
        disk_usage_gb=details.get("disk_usage_gb"),
        memory_usage_gb=details.get("memory_usage_gb"),
        occurred_at=details.get("timestamp"),
    )


def _exception_type(stack_trace: str | None) -> str | None:
    """The class name the traceback ends on, which is what the old record implied."""
    lines = [line for line in (stack_trace or "").splitlines() if line.strip()]
    if not lines:
        return None
    head = lines[-1].split(":", 1)[0].strip()
    return head.rsplit(".", 1)[-1] or None


def _ran_in_docker(record: dict[str, Any]) -> bool:
    """The resolved sandbox driver of the record's task config; with no resolved config, a workspace
    path under ``/workspace``."""
    resolved = (record.get("task_config") or {}).get("resolved")
    if resolved is None:
        return (record.get("sandbox_path") or "").startswith("/workspace")
    return (resolved.get("sandbox") or {}).get("driver") == "docker"


def _environment(record: dict[str, Any], *, environment: dict[str, Any]) -> EnvironmentInfo:
    driver_is_docker = _ran_in_docker(record)
    return EnvironmentInfo(
        kind="docker" if driver_is_docker else "local",
        isolation="container" if driver_is_docker else "none",
        user="root" if driver_is_docker else None,
        versions=Versions(
            coder_eval=environment.get("coder_eval"),
            git_commit=environment.get("git_commit"),
            skills_git_commit=environment.get("skills_git_commit"),
            tool_plugins=environment.get("tool_plugins"),
            packages={key: environment[key] for key in PACKAGE_KEYS if key in environment},
            installed_tools=environment.get("installed_tools"),
        ),
        reported={key: value for key, value in environment.items() if key not in TYPED_ENVIRONMENT_KEYS},
    )


def _harness(record: dict[str, Any], *, environment: dict[str, Any]) -> HarnessInfo:
    config = record.get("agent_config") or {}
    return HarnessInfo(
        kind=record.get("agent_type") or "unknown",
        contract=contract(environment),
        contract_reported=contract_reported(environment),
        requested=Requested(
            model=config.get("model"),
            permission_mode=config.get("permission_mode"),
            allowed_tools=config.get("allowed_tools"),
            disallowed_tools=config.get("disallowed_tools"),
        ),
        applied=Applied(
            model=record.get("model_used"),
            system_prompt_semantics=environment.get("system_prompt_semantics"),
            launch_options=record.get("sdk_options"),
        ),
    )


def _command_result(item: dict[str, Any]) -> CommandResult:
    return CommandResult(
        command=item["command"],
        exit_code=item.get("exit_code"),
        stdout=item.get("stdout") or "",
        stderr=item.get("stderr") or "",
        duration_ms=ms(item.get("duration_seconds")),
        error=item.get("error"),
    )


def _dialog(simulation: dict[str, Any], *, row: dict[str, Any]) -> DialogInfo:
    """The simulator's price is the row's, because the old replicate file never stored one."""
    price = row.get("simulator_cost_usd")
    return DialogInfo(
        n_trials=simulation["n_trials"],
        trial_index=simulation["replicate_index"],
        total_turns=simulation["total_turns"],
        stop_reason=_DIALOG_STOP_BY_OLD_REASON.get(simulation["stop_reason"]) or simulation["stop_reason"],
        simulator_model=simulation.get("simulator_model"),
        simulator_usage=Usage(
            uncached_input=simulation.get("simulator_input_tokens"),
            output=simulation.get("simulator_output_tokens"),
        ),
        simulator_failures=simulation.get("simulator_failures") or 0,
        cost=Cost(usd=price, source="rate_card") if price is not None else None,
    )
