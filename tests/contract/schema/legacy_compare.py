"""How the Evalboard bridge's view is compared with a 0.12.7 record.

Every old field is compared exactly, and the view adds no key outside `NEW_KEYS`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Literal, TypeGuard

from coder_eval.schema.records.common import MS_DECIMALS


FLOAT_TOLERANCE = 1e-12

DifferenceKind = Literal["value", "missing", "length"]

_ANY_INDEX = "[]"

Segments = tuple[str, ...]

NEW_KEYS: frozenset[str] = frozenset(
    {
        ".agent_config.effort",
        ".early_stop.tool_calls_remaining_at_stop",
        ".environment_info.claude-agent-sdk",
        ".environment_info.harness_contract",
        ".environment_info.harness_contract.empty_turn_exempt",
        ".environment_info.harness_contract.home_files",
        ".environment_info.harness_contract.sdk_package",
        ".environment_info.harness_contract.session_resume",
        ".environment_info.harness_contract.stall_seconds",
        ".environment_info.harness_contract.version_range",
        ".environment_info.harness_version",
        ".environment_info.installed_tools",
        ".environment_info.system_prompt_semantics",
        ".grading_ms",
        ".iterations[].harness_startup_ms",
        ".iterations[].harness_teardown_ms",
        ".iterations[].max_turns_exhausted",
        ".iterations[].messages[].first_output_latency_ms",
        ".iterations[].tool_calls_exhausted",
        ".iterations[].tool_union_ms",
        ".max_turns_exhausted",
        ".model_turns",
        ".setup_ms",
        ".task_config.resolved.agent.effort",
        ".task_config.resolved.run_limits.expected_tool_calls",
        ".task_config.resolved.run_limits.expected_turns",
        ".task_config.resolved.run_limits.max_tool_calls",
        ".task_config.resolved.run_limits.max_turn_retries",
        ".task_config.resolved.run_limits.max_turns",
        ".task_config.resolved.sandbox.docker.grade_isolation",
        ".task_config.resolved.sandbox.docker.integrity",
        ".task_config.resolved.sandbox.docker.user",
        ".task_config.resolved.simulation.effort",
        ".task_config.resolved.simulation.max_reply_tokens",
        ".task_config.resolved.simulation.turns",
        ".task_config.resolved.success_criteria[].match_on",
        ".task_config.resolved.success_criteria[].read_only",
        ".task_config.resolved.success_criteria[].ungraded_exit_code",
        ".tool_calls_exhausted",
    }
)
"""The keys the view emits that some captured records predate, written as ``.a[].b``."""


@dataclass(frozen=True)
class Difference:
    path: str
    kind: DifferenceKind
    new: Any = None
    old: Any = None


def compare(view: Any, old: Any, *, rounded_durations: bool = False) -> list[Difference]:
    """Every field the old record carries that the view does not reproduce.

    The old record is the specification: a key it lacks is reported by :func:`new_keys`. Two floats
    are equal within ``rel_tol=1e-12``; ``rounded_durations`` also accepts half the last digit a
    record writes for a duration, for a view whose durations are rounded.
    """
    return _compare(view, old, (), "", rounded=rounded_durations)


def new_keys(view: Any, old: Any) -> list[str]:
    """Every key the view emits that the old record has no entry for and `NEW_KEYS` does not name."""
    return sorted(shown for shown in map(_show, _new_keys(view, old, ())) if shown not in NEW_KEYS)


def _is_number(value: Any) -> TypeGuard[int | float]:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _duration_tolerance(at: Segments) -> float:
    """Half the last written digit of the duration named by the last key in ``at``; else ``0.0``."""
    named = next((segment for segment in reversed(at) if segment != _ANY_INDEX), "")
    if named.endswith("_ms"):
        return 0.5 * 10**-MS_DECIMALS
    if named.endswith("_seconds") or named in {"duration", "average_duration"}:
        return 0.5 * 10 ** -(MS_DECIMALS + 3)
    return 0.0


def _compare(view: Any, old: Any, at: Segments, shown: str, *, rounded: bool) -> list[Difference]:
    if isinstance(view, dict) and isinstance(old, dict):
        return [problem for key in old for problem in _compare_key(view, old, key, at, shown, rounded=rounded)]
    if isinstance(view, list) and isinstance(old, list):
        if len(view) != len(old):
            return [Difference(shown, "length", len(view), len(old))]
        return [
            problem
            for index, (a, b) in enumerate(zip(view, old, strict=True))
            for problem in _compare(a, b, (*at, _ANY_INDEX), f"{shown}[{index}]", rounded=rounded)
        ]
    if _is_number(view) and _is_number(old):
        tolerance = _duration_tolerance(at) if rounded else 0.0
        equal = math.isclose(view, old, rel_tol=FLOAT_TOLERANCE, abs_tol=tolerance)
        return [] if equal else [Difference(shown, "value", view, old)]
    same = view == old and isinstance(view, bool) == isinstance(old, bool)
    return [] if same else [Difference(shown, "value", view, old)]


def _compare_key(
    view: dict[str, Any], old: dict[str, Any], key: str, at: Segments, shown: str, *, rounded: bool
) -> list[Difference]:
    named = f"{shown}.{key}"
    if key in view:
        return _compare(view[key], old[key], (*at, key), named, rounded=rounded)
    return [Difference(named, "missing", None, old[key])]


def _new_keys(view: Any, old: Any, at: Segments) -> set[Segments]:
    if isinstance(view, dict) and isinstance(old, dict):
        return {(*at, key) for key in view if key not in old} | {
            item for key in view if key in old for item in _new_keys(view[key], old[key], (*at, key))
        }
    if isinstance(view, list) and isinstance(old, list) and len(view) == len(old):
        return {item for a, b in zip(view, old, strict=True) for item in _new_keys(a, b, (*at, _ANY_INDEX))}
    return set()


def _show(path: Segments) -> str:
    return "".join(segment if segment == _ANY_INDEX else f".{segment}" for segment in path)
