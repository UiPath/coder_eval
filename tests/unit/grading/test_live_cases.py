"""The live contract cases build on their own, so a criterion change that breaks one names this module."""

from __future__ import annotations

import importlib

import pytest

from coder_eval.grading.live_cases import LiveCase


def test_the_live_cases_module_imports_on_its_own() -> None:
    module = importlib.import_module("coder_eval.grading.live_cases")
    assert module.SKILL_TRIGGERED_CASES
    assert module.COMMAND_EXECUTED_CASES


@pytest.mark.parametrize("name", ["SKILL_TRIGGERED_CASES", "COMMAND_EXECUTED_CASES"])
def test_every_live_case_criterion_round_trips_through_its_model(name: str) -> None:
    cases: tuple[LiveCase, ...] = getattr(importlib.import_module("coder_eval.grading.live_cases"), name)
    for live_case in cases:
        criterion = live_case.criterion
        assert type(criterion).model_validate(criterion.model_dump()) == criterion
        assert live_case.case.prefixes
