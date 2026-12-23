"""Every float that gates a run or a verdict refuses NaN and Inf (ADR 0014)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from coder_eval.schema.inputs.criteria import FileExistsCriterion, UiPathEvalCriterion
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.inputs.sandbox import ResourceLimits
from coder_eval.schema.records.common import Cost, Measured
from coder_eval.schema.records.suite import ThresholdCheck


NON_FINITE = [float("nan"), float("inf"), float("-inf")]


def _file_exists(**fields: Any) -> FileExistsCriterion:
    return FileExistsCriterion.model_validate({"type": "file_exists", "description": "d", "path": "x", **fields})


@pytest.mark.parametrize("value", NON_FINITE)
def test_suite_thresholds_refuse_a_non_finite_minimum(value: float) -> None:
    with pytest.raises(ValidationError, match="finite number"):
        _file_exists(suite_thresholds={"accuracy": value})


def test_empty_suite_thresholds_stay_valid() -> None:
    assert _file_exists(suite_thresholds={}).suite_thresholds == {}


def test_uipath_eval_thresholds_refuse_nan() -> None:
    with pytest.raises(ValidationError, match="finite number"):
        UiPathEvalCriterion(description="d", agent_name="a", eval_set="s", thresholds={"accuracy": float("nan")})


def test_max_usd_refuses_inf_and_accepts_null() -> None:
    with pytest.raises(ValidationError, match="finite number"):
        RunLimits(max_usd=float("inf"))
    assert RunLimits(max_usd=None).max_usd is None


def test_max_cpus_refuses_inf() -> None:
    with pytest.raises(ValidationError, match="finite number"):
        ResourceLimits(max_cpus=float("inf"))


def test_the_other_constraints_still_hold() -> None:
    with pytest.raises(ValidationError, match="greater than 0"):
        RunLimits(max_usd=0.0)
    with pytest.raises(ValidationError, match="greater than 0"):
        ResourceLimits(max_cpus=0.0)


def test_a_threshold_check_refuses_a_nan_minimum() -> None:
    with pytest.raises(ValidationError, match="finite number"):
        ThresholdCheck(metric="accuracy", min_value=float("nan"), passed=False)


def test_a_finite_threshold_check_round_trips_through_json() -> None:
    check = ThresholdCheck(metric="accuracy", min_value=0.9, actual_value=0.5, passed=False)
    assert ThresholdCheck.model_validate_json(check.model_dump_json()) == check


@pytest.mark.parametrize(
    "build",
    [
        lambda: _file_exists(weight=float("inf")),
        lambda: Measured(value=float("nan")),
        lambda: Cost(usd=float("inf")),
    ],
    ids=["weight", "measured-value", "cost-usd"],
)
def test_the_sites_that_named_it_inline_still_refuse_non_finite(build: Any) -> None:
    with pytest.raises(ValidationError, match="finite number"):
        build()
