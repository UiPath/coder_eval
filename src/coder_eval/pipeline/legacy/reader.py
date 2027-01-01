"""Read a 0.12.7 ``task.json`` into the current records. The only reader of the old shape.

The old record arrives as untrusted ``dict`` data — never through a copied model — and every
leaf it carries lands in one named slot. Nothing is passed through untyped, and a fact the old
record does not carry stays ``None``.

Facts the old record has no room for, and which therefore stay ``None`` on every migrated
replicate: ``Grade.integrity`` (an old run has no ``docker diff``), ``ExecutionRecord.model_turns``
(the monitor that counts it did not exist), ``EnvironmentInfo.image``/``image_digest``,
``Versions.harness_cli``, ``WorkspaceInfo.snapshot_ref``/``tree_digest``/``changed_files``,
``Applied.skills_listed``/``tools_listed``/``mcp_tools``, and every ``ToolCallExtension.canonical_name`` the
baseline did not already canonicalise.

Later 0.12 facts that are not read: a turn's ``provider_errors`` (0.12.8 and later) and a row's
``error_phase``, ``error_history`` and ``record_kind`` (0.12.17 and later), so an ``ERROR`` row whose
grading failed migrates as ``CRASHED``.

``Applied.launch_options`` keeps the old ``sdk_options`` dump verbatim, ``env`` included. That
dump can hold a credential the run put in the agent's environment, so a migrated record is as
sensitive as the run directory it came from; ``migrate`` does not redact it.
"""

from __future__ import annotations

import copy
import logging
import math
from collections.abc import Mapping
from typing import Any

from coder_eval.grading.grade import reference_similarity
from coder_eval.pipeline.legacy.compat_values import LEGACY_BACKENDS
from coder_eval.pipeline.legacy.detail import criterion_detail, criterion_spend, criterion_weight
from coder_eval.pipeline.legacy.execution import agent_cost, contract, execution_record, usage_of
from coder_eval.pipeline.legacy.steps import steps_of_turn
from coder_eval.schema.inputs.agent_config import BaseAgentConfig, kind_configs
from coder_eval.schema.inputs.enums import ApiBackend, PreservationMode
from coder_eval.schema.inputs.limits import DEFAULT_STOP_EARLY_GATE_THRESHOLD
from coder_eval.schema.inputs.routing import (
    RECORDED_ROUTE_PARAMS,
    ApiRoute,
    BedrockRoute,
    DirectRoute,
    LiteLLMRoute,
    unrecorded_params,
)
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records import views
from coder_eval.schema.records.atif import AtifAgent, Step, Trajectory
from coder_eval.schema.records.common import (
    Cost,
    Outcome,
    Reconciliation,
    ReplicateKey,
    Timing,
    Usage,
    as_score,
    ms,
)
from coder_eval.schema.records.extension import (
    Applied,
    HarnessRef,
    ProviderCall,
    TrajectoryExtension,
    TurnEntry,
    with_extension,
)
from coder_eval.schema.records.grade import CriterionResult, Gate, Grade, Grader
from coder_eval.schema.records.plan import LineageEntry, Routes, TaskPlan
from coder_eval.schema.records.replicate import Replicate


logger = logging.getLogger(__name__)

RETIRED_KEYS: frozenset[str] = frozenset(
    {
        "require_token_telemetry",
        "turns_remaining_at_stop",
        "initial_prompt_file",
        "system_prompt_file",
        "working_directory_prefix",
    }
)
"""Keys an old record stores that no current field holds.

``require_token_telemetry``, ``initial_prompt_file`` and ``system_prompt_file`` are config fields
the current config does not have. ``working_directory_prefix`` (0.12.17) is dropped at either
value: ``true`` is what every 0.12.7 run did, and ``false`` (send each prompt byte-for-byte) is what
the current runner does; no current field holds either fact. ``turns_remaining_at_stop`` is the
0.11.5 and 0.12.7 model-turn headroom, which no current field holds: it is not the tool-call
headroom of ``tool_calls_remaining_at_stop``, so a migrated record keeps that one ``None``.

Dropped wherever they appear, because a YAML-facing model forbids an extra key and no current model
can emit one either: keeping them would refuse the whole stored task on the way in, and then
compare the projection against a key nothing writes.
"""

RETIRED_CRITERION_KEYS: dict[str, frozenset[str]] = {
    "cli_called": frozenset({"log"}),
    "reference_comparison": frozenset({"similarity_threshold"}),
}
"""Criterion ``type`` -> the keys 0.12.7 stored on it that no current field holds.

Scoped by type rather than dropped everywhere, because ``log`` is a name another block could
carry. ``cli_called.log`` named a workspace file; coder-eval reads the recorder's lines off the run's
stream, so the criterion has nowhere to put a path and would refuse the whole stored task.
``reference_comparison.similarity_threshold`` was 0.12.7's name of the one threshold,
and 0.12.7 stored ``pass_threshold`` with the same value.
"""


UNSET_LEGACY_KEYS: dict[tuple[str, ...], dict[str, Any]] = {
    ("sandbox", "docker"): {"egress_allowlist": [], "grading_network": None, "grading_egress_allowlist": []},
}
"""Block path inside ``task_config.resolved`` -> the keys that 0.12 added to it, each with the value
that means "not set": the three docker keys of 0.12.17.

An agent block's keys are its config class's ``legacy_unset_keys`` (``BaseAgentConfig`` for an agent
with no ``type``); a block whose ``type`` has no installed config class keeps every key.
"""

UNHELD_LEGACY_VALUES: dict[tuple[str, ...], frozenset[str]] = {
    ("sandbox", "docker", "network"): frozenset({"llm_only"})
}
"""Key path inside ``task_config.resolved`` -> the 0.12 values its current field does not allow."""


class UnheldLegacyValueError(ValueError):
    """A 0.12 value that no current field holds; its message names the key, never the value."""

    def __init__(self, path: str) -> None:
        super().__init__(f"{path} holds a value that no current field holds")


def without_unset_legacy_keys(resolved: Any) -> Any:
    """``resolved`` without the 0.12 keys that hold their default, on a copy.

    The keys are :data:`UNSET_LEGACY_KEYS` in ``sandbox.docker``, and the config class's
    ``legacy_unset_keys`` in the task's ``agent`` and in each criterion's; a default of ``...`` drops
    the key at any value. Raises :class:`UnheldLegacyValueError` for a key that holds another value,
    and for a value in :data:`UNHELD_LEGACY_VALUES`. The lineage and the recorded contract keep the
    keys, because no model refuses them there. A shape with no block to read is returned as it
    is, so the model validation refuses it.
    """
    if not isinstance(resolved, dict):
        return resolved
    kept = copy.deepcopy(resolved)
    for (*path, key), unheld in UNHELD_LEGACY_VALUES.items():
        value = (_block(kept, tuple(path)) or {}).get(key)
        if isinstance(value, str) and value in unheld:
            raise UnheldLegacyValueError(".".join((*path, key)))
    blocks = [(path, _block(kept, path)) for path in (("agent",), *UNSET_LEGACY_KEYS)]
    criteria = kept.get("success_criteria")
    if isinstance(criteria, list):
        blocks += [((f"success_criteria[{i}]", "agent"), _block(c, ("agent",))) for i, c in enumerate(criteria)]
    for path, block in blocks:
        if block is None:
            continue
        for key, default in _unset_keys(path, block).items():
            if key in block:
                if default is not ... and block[key] != default:
                    raise UnheldLegacyValueError(".".join((*path, key)))
                del block[key]
    return kept


def _unset_keys(path: tuple[str, ...], block: dict[str, Any]) -> Mapping[str, Any]:
    """The 0.12 keys of the block at ``path``, each with its 0.12 default, or ``...`` for any value."""
    if path[-1] != "agent":
        return UNSET_LEGACY_KEYS[path]
    agent_type = block.get("type")
    config = BaseAgentConfig if agent_type is None else kind_configs().get(str(agent_type))
    return {} if config is None else config.legacy_unset_keys


def _block(node: Any, path: tuple[str, ...]) -> dict[str, Any] | None:
    for part in path:
        node = node.get(part) if isinstance(node, dict) else None
    return node if isinstance(node, dict) else None


def normalise_legacy(old: Any) -> Any:
    """Drop every retired name, on a copy.

    A retired key is a field the current records have no model for, so neither side of the parity comparison may
    carry it: :data:`RETIRED_KEYS` wherever it appears, :data:`RETIRED_CRITERION_KEYS` on its own
    criterion. The two cap names are facts, not spellings, and are kept.
    """
    if isinstance(old, dict):
        retired = RETIRED_KEYS | RETIRED_CRITERION_KEYS.get(str(old.get("type")), frozenset())
        return {key: normalise_legacy(value) for key, value in old.items() if key not in retired}
    if isinstance(old, list):
        return [normalise_legacy(item) for item in old]
    return old


def records_from_legacy(
    old: dict[str, Any], *, row: dict[str, Any] | None, run_id: str, key: ReplicateKey
) -> Replicate:
    """Read one old ``task.json`` into a plan entry, an execution, a trajectory and its grades.

    ``row`` is the run's own ``run.json`` entry, which supplies the facts the replicate file
    does not carry: ``tags``, ``task_path`` and the simulator price. ``key`` is the caller's,
    because a replicate is addressed by where it sits on disk: the directory outranks both the
    record's own ``task_id``/``variant_id`` and the row's ``replicate_index``, and one key means
    the plan and the store cannot disagree about where a replicate goes.
    """
    record = normalise_legacy(old)
    environment = record.get("environment_info") or {}
    task_plan = _task_plan(record, row=row or {}, key=key, environment=environment)
    trajectory = _trajectory(record, environment=environment)
    return Replicate(
        task_plan=task_plan,
        execution=execution_record(
            record, row=row or {}, key=key, run_id=run_id, environment=environment, task=task_plan.task
        ),
        trajectory=trajectory,
        grades=tuple(_grades(record, environment=environment, routes=task_plan.routes)),
    )


def _task_plan(
    record: dict[str, Any], *, row: dict[str, Any], key: ReplicateKey, environment: dict[str, Any]
) -> TaskPlan:
    config = record.get("task_config")
    task = TaskDefinition.model_validate(without_unset_legacy_keys(config["resolved"])) if config else None
    lineage = {
        path: LineageEntry.model_validate(entry) for path, entry in ((config or {}).get("lineage") or {}).items()
    }
    return TaskPlan(
        key=key,
        task=task,
        load_error=None if task is not None else (record.get("task_description") or "the task did not load"),
        source_yaml=(config or {}).get("source_yaml"),
        source_file=(config or {}).get("source_file"),
        lineage=lineage,
        harness=HarnessRef(kind=record.get("agent_type") or "unknown", contract=contract(environment)),
        routes=_routes(environment, task),
        tags=list(row.get("tags") or []) if "tags" in row else None,
        task_path=row.get("task_path"),
        preservation=PreservationMode.NONE,
    )


def _routes(environment: dict[str, Any], task: TaskDefinition | None) -> Routes:
    """The agent and simulator routes carry only their recorded kind; the judge route, its overrides too."""
    return Routes(
        agent=_route(environment.get("api_routing"), environment),
        judge=_judge_route(environment, task),
        simulator=_route(environment.get("simulator_routing"), environment),
    )


def _judge_route(environment: dict[str, Any], task: TaskDefinition | None) -> ApiRoute | None:
    """A LiteLLM judge route keeps the recorded ``checker_context.api_route`` model and overrides.

    ``eval_routing`` picks the kind, because it is what ran. The route is read from the record,
    not resolved: ``resolve/routes.py`` builds a route from this host's settings. A recorded
    ``params`` key outside :data:`RECORDED_ROUTE_PARAMS` is dropped: an old run directory is
    untrusted, so the host a judge calls with this host's credentials comes from this host's
    environment. A Bedrock or Direct judge route keeps the recorded ``checker_context.api_route``
    model too, when that ``api_route`` names no backend or the same one.
    """
    name = environment.get("eval_routing")
    backend = LEGACY_BACKENDS.get(name or "")
    context = task.checker_context if task is not None else None
    api_route = context.api_route if context is not None else None
    if backend is not ApiBackend.LITELLM:
        same = api_route is not None and api_route.route in (None, backend)
        return _route(name, environment, model=api_route.model if api_route is not None and same else None)
    return LiteLLMRoute(
        model=(api_route.model if api_route is not None else None) or environment.get("eval_model"),
        params=_recorded_params(api_route.params if api_route is not None else None),
        env_params=api_route.env_params if api_route is not None else None,
    )


def _recorded_params(params: dict[str, Any] | None) -> dict[str, Any] | None:
    dropped = unrecorded_params(params)
    if params is None or not dropped:
        return params
    logger.warning(
        "dropping the recorded judge params %s: an old run keeps only %s", dropped, sorted(RECORDED_ROUTE_PARAMS)
    )
    return {key: value for key, value in params.items() if key not in dropped}


def _route(name: str | None, environment: dict[str, Any], *, model: str | None = None) -> ApiRoute | None:
    match LEGACY_BACKENDS.get(name or ""):
        case ApiBackend.DIRECT:
            return DirectRoute(model=model)
        case ApiBackend.BEDROCK:
            return BedrockRoute(region=environment.get("aws_region") or "", model=model)
        case ApiBackend.LITELLM:
            return LiteLLMRoute()
        case None:
            return None


def _grades(record: dict[str, Any], *, environment: dict[str, Any], routes: Routes) -> list[Grade]:
    """One grade, unless 0.12 did not grade the replicate (:func:`_was_graded`).

    A record with no ``completed_at`` has its grade stamped with the start; the projection reads
    ``completed_at`` from the execution record, not here.
    """
    if not _was_graded(record):
        return []
    early_stop = record.get("early_stop")
    threshold = (early_stop or {}).get("gate_threshold")
    weighted = record.get("weighted_score")
    criteria = [_criterion(item) for item in record.get("success_criteria_results") or []]
    return [
        Grade(
            graded_at=record.get("completed_at") or record["started_at"],
            duration_ms=record.get("grading_ms"),
            grader=Grader(
                where="host",
                coder_eval_version=environment.get("coder_eval"),
                trigger="migrate",
                workspace="path",
                route=routes.judge,
            ),
            criteria=criteria,
            weighted_score=as_score(weighted),
            gate=Gate(
                kind="armed" if early_stop else "all",
                passed=record.get("final_status") == "SUCCESS",
                threshold=threshold if threshold is not None else DEFAULT_STOP_EARLY_GATE_THRESHOLD,
            ),
            verdict="PASS" if record.get("final_status") == "SUCCESS" else "FAIL",
            diagnostics=[_criterion(item) for item in record.get("post_failure_criteria_results") or []],
            reference_similarity=reference_similarity(criteria),
        )
    ]


def _was_graded(record: dict[str, Any]) -> bool:
    """Whether 0.12 graded the replicate: it is not ``NOT_GRADED``, and it has a score or an evaluated result.

    0.12 gave a score to each replicate that it graded, a ``0.0`` when no criterion ran. A replicate that
    failed under ``execute``, that 0.12 could not start, or whose container left no record, has a ``null``
    score. A task timeout under ``execute`` also has a ``not_evaluated`` result for each criterion: no
    criterion ran. An interrupted ``execute`` left the ``FAILURE`` that 0.12 writes before the agent runs.
    With no grade, a ``FAILURE`` or a turn cap is ``NOT_GRADED``, also beside graded rows.

    Raises:
        KeyError: the record has no ``final_status``, so it is torn, and `migrate` quarantines it.
    """
    if record["final_status"] == "NOT_GRADED":
        return False
    results = [
        *(record.get("success_criteria_results") or []),
        *(record.get("post_failure_criteria_results") or []),
    ]
    return record.get("weighted_score") is not None or any(
        item.get("evaluation_status") != "not_evaluated" for item in results
    )


def _criterion(item: dict[str, Any]) -> CriterionResult:
    usage, cost = criterion_spend(item)
    return CriterionResult(
        type=item["criterion_type"],
        description=item["description"],
        weight=criterion_weight(item),
        pass_threshold=item["pass_threshold"],
        gating=item["gating"],
        score=as_score(item.get("score")),
        passed=None if item.get("score") is None else item["score"] >= item["pass_threshold"],
        status=item.get("evaluation_status") or "evaluated",
        details=item.get("details"),
        error=item.get("error"),
        detail=criterion_detail(item),
        usage=usage,
        cost=cost,
    )


def _trajectory(record: dict[str, Any], *, environment: dict[str, Any]) -> Trajectory | None:
    """A trajectory exists iff the replicate ran at least one turn."""
    turns = record.get("iterations") or []
    if not turns:
        return None
    steps: list[Step] = []
    entries: list[TurnEntry] = []
    attempts: dict[int, int] = {}
    for turn in turns:
        number = turn["iteration"]
        attempt = attempts.get(number, 0) + 1
        attempts[number] = attempt
        steps += steps_of_turn(turn, number=number, attempt=attempt, first_step=len(steps) + 1)
        entries.append(_turn_entry(turn, number=number, attempt=attempt))
    return Trajectory(
        agent=AtifAgent(
            name=record.get("agent_type") or "unknown",
            version=environment.get("cli_version") or "unknown",
            model_name=record.get("model_used"),
        ),
        steps=steps,
        extra=with_extension(
            None,
            TrajectoryExtension(
                harness=HarnessRef(kind=record.get("agent_type") or "unknown", contract=contract(environment)),
                applied=Applied(model=record.get("model_used")),
                usage=usage_of(record.get("total_token_usage")),
                cost=agent_cost(record),
                turns=entries,
            ),
        ),
    )


def _turn_entry(turn: dict[str, Any], *, number: int, attempt: int) -> TurnEntry:
    summary = turn.get("result_summary") or {}
    reconciliation = next((item for item in turn.get("messages") or [] if item.get("role") == "reconciliation"), None)
    return TurnEntry(
        turn=number,
        attempt=attempt,
        started_at=turn.get("timestamp"),
        outcome=Outcome.CRASHED if turn.get("crashed") else Outcome.COMPLETED,
        stop_reason=summary.get("stop_reason"),
        hit_tool_call_cap=bool(turn.get(views.CAP_FLAGS[Outcome.TOOL_CALL_CAP])),
        error=turn.get("crash_reason"),
        usage=usage_of(turn.get("token_usage")),
        reconciliation=_reconciliation(reconciliation),
        cost=_turn_cost(turn.get("token_usage")),
        provider_calls=[_provider_call(call) for call in turn.get("provider_call_costs") or []],
        harness_reported_turns=turn.get("num_turns"),
        assistant_turns=turn.get("assistant_turn_count"),
        final_reply=summary.get("result"),
        timing=Timing(
            head_ms=turn.get("harness_startup_ms"),
            generation_ms=_generationms(turn),
            tool_ms=turn.get("tool_union_ms"),
            tail_ms=turn.get("harness_teardown_ms"),
        ),
        model=turn.get("model_used"),
        duration_ms=ms(turn.get("duration_seconds")),
        result_subtype=summary.get("subtype"),
        is_error=summary.get("is_error"),
        agent_output=turn.get("agent_output"),
    )


def _generationms(turn: dict[str, Any]) -> float | None:
    """The turn's generation bucket, summed over its MAIN-THREAD agent messages.

    The old turn record stores no such total; the collector derived it the same way, and a
    sub-agent's generations are already inside the spawning call's own interval.
    """
    windows = [
        message.get("generation_duration_ms")
        for message in turn.get("messages") or []
        if message.get("role") == "assistant" and message.get("parent_tool_use_id") is None
    ]
    measured = [window for window in windows if isinstance(window, int | float) and math.isfinite(window)]
    return sum(measured) if measured else None


def _provider_call(call: dict[str, Any]) -> ProviderCall:
    """One proxy-captured call. Its price is the real bill, so its source is ``proxy_actual``."""
    price = call.get("cost_usd")
    return ProviderCall(
        call_id=call.get("call_id"),
        cost=Cost(
            usd=price, source="proxy_actual" if price is not None else "none", provider_call_id=call.get("call_id")
        ),
        usage=Usage(
            uncached_input=call.get("input_tokens"),
            output=call.get("output_tokens"),
            cache_creation=call.get("cache_write_tokens"),
            cache_read=call.get("cache_read_tokens"),
        ),
    )


def _turn_cost(usage: dict[str, Any] | None) -> Cost | None:
    if not usage or usage.get("total_cost_usd") is None:
        return None
    return Cost(usd=usage["total_cost_usd"], source="rate_card")


def _reconciliation(message: dict[str, Any] | None) -> Reconciliation | None:
    if message is None:
        return None
    return Reconciliation(
        uncached_input=message.get("input_tokens", 0),
        output=message.get("output_tokens", 0),
        cache_creation=message.get("cache_creation_tokens", 0),
        cache_read=message.get("cache_read_tokens", 0),
        note=message.get("note", ""),
    )
