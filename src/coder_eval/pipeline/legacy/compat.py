"""``task_json_view``: today's ``task.json``, projected from the current records.

A reader of the records. The plugin skills, the evalboard and every script that reads
``task.json`` migrate at their own pace, and during the migration this projection is the parity
test for the new records (arch#reconstructing-0-12-7). While the Evalboard bridge is on, ``publish`` also writes
its output as ``task.json``.

Every value it emits comes from a record or from a view over the trajectory; nothing is carried
through from the old JSON, so a field that cannot be reproduced is a failing parity test rather
than a passthrough that hides a missing slot.
"""

from __future__ import annotations

from typing import Any

from coder_eval.pipeline.legacy.compat_turns import iteration_views
from coder_eval.pipeline.legacy.compat_values import (
    JUDGE_TYPES,
    LEGACY_ROUTE_KINDS,
    MAX_TURNS_EXHAUSTED,
    VERSION_KEYS,
    legacy_weighted_score,
    stamp,
    usage_view,
)
from coder_eval.schema.records import views
from coder_eval.schema.records.common import Cost, Unmeasured, Usage, score_value, seconds
from coder_eval.schema.records.execution import ExecutionRecord, Versions
from coder_eval.schema.records.grade import CriterionResult, JudgeDetail, is_unrunnable
from coder_eval.schema.records.plan import TaskPlan
from coder_eval.schema.records.replicate import Replicate
from coder_eval.schema.status import FinalStatus


LOG_TAIL_STATUSES: frozenset[FinalStatus] = frozenset(
    {
        FinalStatus.ERROR,
        FinalStatus.BUILD_FAILED,
        FinalStatus.TIMEOUT,
        FinalStatus.FAILURE,
        FinalStatus.TOKEN_BUDGET_EXCEEDED,
        FinalStatus.COST_BUDGET_EXCEEDED,
    }
)
"""The statuses whose ``task.json`` carries ``error_log_tail``: an allowlist, as 0.12.7's
was. A success, a cap and an ungraded run are no diagnosis of something going wrong."""


def task_json_view(replicate: Replicate) -> dict[str, Any]:
    """One executed replicate in the shape today's ``task.json`` has, key for key.

    Raises:
        ValueError: the replicate has no execution record.
    """
    execution = replicate.executed()
    task_plan, verdict = replicate.task_plan, replicate.last_grade
    error = execution.error
    return {
        "task_id": execution.identity.task_id,
        "variant_id": execution.identity.variant_id,
        "task_description": _description(task_plan),
        "agent_type": execution.harness.kind,
        "model_used": replicate.model_used,
        "started_at": stamp(execution.started_at),
        "completed_at": stamp(execution.ended_at),
        "duration_seconds": seconds(execution.timing.total_ms),
        "setup_ms": execution.timing.setup_ms,
        "grading_ms": verdict.duration_ms if verdict is not None else None,
        "final_status": legacy_status(replicate.status),
        **replicate.cap_flags,
        "weighted_score": legacy_weighted_score(
            verdict.weighted_score if verdict is not None else Unmeasured(),
            replicate.status,
            verdict,
            error.boundary if error is not None else None,
        ),
        "iteration_count": replicate.iteration_count,
        "success_criteria_results": [legacy_criterion(item) for item in (verdict.criteria if verdict else [])],
        "post_failure_criteria_results": [legacy_criterion(item) for item in (verdict.diagnostics if verdict else [])],
        "iterations": iteration_views(replicate),
        "model_turns": execution.model_turns,
        "error_message": error.message if error is not None else None,
        "error_details": _error_details(execution),
        "error_log_tail": execution.log_tail if replicate.status in LOG_TAIL_STATUSES else None,
        "environment_info": _environment_info(task_plan, execution),
        "agent_config": views.agent_config(task_plan, mode="json"),
        "sdk_options": views.launch_options(execution),
        "sandbox_path": execution.workspace.path if execution.workspace is not None else None,
        "task_config": _task_config(task_plan),
        "command_stats": _command_stats(replicate),
        "actual_commands": replicate.actual_commands,
        "total_assistant_turns": replicate.total_assistant_turns,
        "commands_efficiency": replicate.commands_efficiency,
        "expected_commands": replicate.expected_commands,
        "total_token_usage": _total_token_usage(execution),
        "pre_run_results": [_command_result(item) for item in execution.pre_run],
        "post_run_results": [_command_result(item) for item in execution.post_run],
        "simulation": _simulation(execution),
        "early_stop": _early_stop(execution),
    }


def legacy_status(value: FinalStatus) -> str:
    """The model-turn cap under the 0.12.7 CLI's name; every other status as itself."""
    return MAX_TURNS_EXHAUSTED if value is FinalStatus.MODEL_TURNS_EXHAUSTED else value.value


def _description(task_plan: TaskPlan) -> str | None:
    if task_plan.task is not None:
        return task_plan.task.description
    return task_plan.load_error


def legacy_criterion(result: CriterionResult) -> dict[str, Any]:
    """The old ``CriterionResult`` and, for a judge or a classification, its subclass fields.

    An unrunnable result reads as 0.12.7's ``0.0`` with its error; the grade keeps no score.
    """
    out: dict[str, Any] = {
        "result_kind": _result_kind(result),
        "criterion_type": result.type,
        "description": result.description,
        "score": 0.0 if is_unrunnable(result) else score_value(result.score),
        "details": result.details,
        "error": result.error,
        "evaluation_status": result.status,
        "pass_threshold": result.pass_threshold,
        "gating": result.gating,
    }
    detail = result.detail
    if isinstance(detail, JudgeDetail):
        out["findings"] = list(detail.findings)
        out["token_usage"] = _usage_view(result.usage, result.cost)
        out["transcript_path"] = detail.transcript_file
    elif out["result_kind"] == "judge":
        out |= {"findings": [], "token_usage": None, "transcript_path": None}
    elif detail is not None and detail.kind == "classification":
        out["observed_label"] = detail.observed_label
        out["expected_label"] = detail.expected_label
    return out


def _result_kind(result: CriterionResult) -> str:
    """A judge that errored before it could grade has no detail, and is still a judge."""
    detail = result.detail
    if isinstance(detail, JudgeDetail) or (detail is None and result.type in JUDGE_TYPES):
        return "judge"
    return "classification" if detail is not None and detail.kind == "classification" else "basic"


def _usage_view(usage: Usage | None, cost: Cost | None) -> dict[str, Any] | None:
    return None if usage is None else usage_view(usage, cost.usd if cost is not None else None)


def _error_details(execution: ExecutionRecord) -> dict[str, Any] | None:
    """The old block existed only when the orchestrator classified the failure."""
    error = execution.error
    if error is None or error.category is None:
        return None
    return {
        "error_category": error.category.value,
        "error_message": error.message,
        "task_id": execution.identity.task_id,
        "agent_name": execution.harness.kind,
        "component": error.component,
        "attempt_number": error.attempt,
        "is_retryable": error.retryable,
        "stack_trace": error.stack_trace,
        "agent_stdout": error.stdout_tail,
        "agent_stderr": error.stderr_tail,
        "error_tip": error.error_tip,
        "retry_delay_seconds": error.retry_delay_seconds,
        "disk_usage_gb": error.disk_usage_gb,
        "memory_usage_gb": error.memory_usage_gb,
        "timestamp": stamp(error.occurred_at),
    }


def _environment_info(task_plan: TaskPlan, execution: ExecutionRecord) -> dict[str, Any]:
    """The union of the version, package, route and reported groups (arch#reconstructing-0-12-7)."""
    environment = execution.environment
    versions = environment.versions
    out: dict[str, Any] = {}
    out["harness_version"] = versions.harness_cli
    out.update(legacy_versions(versions))
    if versions.installed_tools is not None:
        out["installed_tools"] = dict(versions.installed_tools)
    if versions.image_versions is not None:
        out["image_versions"] = dict(versions.image_versions)
    out.update(_route_names(task_plan))
    staged = task_plan.staged_plugins
    if staged is not None and staged.skills_offered:
        out["skills_offered"] = list(staged.skills_offered)
    out["system_prompt_semantics"] = _system_prompt_semantics(task_plan, execution)
    contract = _contract_view(execution)
    if contract is not None:
        out["harness_contract"] = contract
    out.update(environment.reported)
    return out


LEGACY_CLI_KEY = "cli"
"""The ``tool_plugins`` entry the old record kept apart, as ``cli_version``."""


def legacy_versions(versions: Versions) -> dict[str, Any]:
    """``versions`` under the old ``environment_info`` keys; a key with no value is left out.

    ``cli_version`` is the migrated package entry, else the ``"cli"`` entry of ``tool_plugins``,
    which the old ``tool_plugins`` did not carry. The image's declared versions join
    ``tool_plugins``, the map the Evalboard renders; a measured plugin wins on a name clash.
    """
    out: dict[str, Any] = {name: getattr(versions, name) for name in VERSION_KEYS}
    out.update(versions.packages)
    tool_plugins = versions.tool_plugins
    if tool_plugins is not None:
        out["tool_plugins"] = {name: value for name, value in tool_plugins.items() if name != LEGACY_CLI_KEY}
        if "cli_version" not in versions.packages:
            out["cli_version"] = tool_plugins.get(LEGACY_CLI_KEY)
    if versions.image_versions is not None:
        out["tool_plugins"] = {**versions.image_versions, **(out.get("tool_plugins") or {})}
    return {name: value for name, value in out.items() if value is not None}


UNKNOWN_SEMANTICS = "unknown"
"""0.12.7's word for a harness that states no system-prompt semantics."""


def _system_prompt_semantics(task_plan: TaskPlan, execution: ExecutionRecord) -> str:
    """What the harness applied, else ``replace`` when the plan asked for it, else the contract's
    promise, else 0.12.7's ``unknown``.

    No CLI line reads the regime back, so a live record's `Applied` never holds it; the plan does.
    """
    applied = execution.harness.applied.system_prompt_semantics
    if applied is not None:
        return applied
    config = views.agent_config(task_plan) or {}
    if config.get("system_prompt_mode") == "replace" and config.get("system_prompt") is not None:
        return "replace"
    contract = execution.harness.contract
    if contract is not None and contract.system_prompt_semantics is not None:
        return contract.system_prompt_semantics
    return UNKNOWN_SEMANTICS


def _route_names(task_plan: TaskPlan) -> dict[str, Any]:
    routes = task_plan.routes
    out: dict[str, Any] = {}
    for name, route in (
        ("api_routing", routes.agent),
        ("eval_routing", routes.judge),
        ("simulator_routing", routes.simulator),
    ):
        if route is not None:
            out[name] = LEGACY_ROUTE_KINDS[route.kind]
    return out


def _contract_view(execution: ExecutionRecord) -> dict[str, Any] | None:
    reported = execution.harness.contract_reported
    if reported is not None:
        return dict(reported)
    contract = execution.harness.contract
    return contract.model_dump(mode="json", exclude_none=False) if contract is not None else None


def _task_config(task_plan: TaskPlan) -> dict[str, Any] | None:
    if task_plan.task is None:
        return None
    return {
        "resolved": task_plan.task.model_dump(mode="json"),
        "source_yaml": task_plan.source_yaml,
        "source_file": task_plan.source_file,
        "lineage": {path: entry.model_dump(mode="json") for path, entry in task_plan.lineage.items()},
    }


def _command_stats(replicate: Replicate) -> dict[str, Any] | None:
    """The statistics as 0.12.7 published them: an unmeasured ``success_rate`` is ``0.0``."""
    if replicate.command_statistics is None:
        return None
    stats = replicate.command_statistics.model_dump(mode="json")
    return {**stats, "success_rate": 0.0 if stats["success_rate"] is None else stats["success_rate"]}


def _total_token_usage(execution: ExecutionRecord) -> dict[str, Any] | None:
    usage = execution.usage
    if usage.is_unreported():
        return None
    return _usage_view(usage, execution.cost)


def _command_result(item: Any) -> dict[str, Any]:
    return {
        "command": item.command,
        "exit_code": item.exit_code,
        "stdout": item.stdout,
        "stderr": item.stderr,
        "duration_seconds": seconds(item.duration_ms),
        "error": item.error,
    }


def _simulation(execution: ExecutionRecord) -> dict[str, Any] | None:
    dialog = execution.dialog
    if dialog is None:
        return None
    return {
        "n_trials": dialog.n_trials,
        "replicate_index": dialog.trial_index,
        "stop_reason": "error" if dialog.stop_reason == "agent_crashed" else dialog.stop_reason,
        "simulator_input_tokens": dialog.simulator_usage.uncached_input or 0,
        "simulator_output_tokens": dialog.simulator_usage.output or 0,
        "simulator_failures": dialog.simulator_failures,
        "total_turns": dialog.total_turns,
        "simulator_model": dialog.simulator_model,
    }


def _early_stop(execution: ExecutionRecord) -> dict[str, Any] | None:
    early_stop = execution.early_stop
    if early_stop is None:
        return None
    return {
        "reason": early_stop.reason,
        "deciding_criterion_type": early_stop.deciding_criterion_type,
        "deciding_criterion_description": early_stop.deciding_criterion_description,
        "armed_criteria": list(early_stop.armed_criteria),
        "sdk_turn_index": early_stop.sdk_turn_index,
        "tool_call_index": early_stop.tool_call_index,
        "elapsed_seconds": early_stop.elapsed_seconds,
        "tool_calls_remaining_at_stop": early_stop.tool_calls_remaining_at_stop,
        "gate_threshold": early_stop.gate_threshold,
    }
