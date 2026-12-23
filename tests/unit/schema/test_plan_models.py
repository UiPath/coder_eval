"""`Plan.experiment_description`: an additive field that an earlier `plan.json` reads as `None`."""

from __future__ import annotations

import re

import pytest
from pydantic import ValidationError

from coder_eval.schema.records.plan import Plan
from tests import factories


def test_a_plan_without_the_key_validates_and_dumps_null() -> None:
    earlier = factories.plan().model_dump(mode="json")
    del earlier["experiment_description"]
    plan = Plan.model_validate(earlier)
    assert plan.experiment_description is None
    assert plan.model_dump(mode="json")["experiment_description"] is None
    assert plan.schema_version == "1"


def test_a_description_round_trips() -> None:
    plan = factories.plan(experiment_description="Compare two prompts")
    assert Plan.model_validate_json(plan.model_dump_json()).experiment_description == "Compare two prompts"


@pytest.mark.parametrize(
    ("description", "expected"), [("x", "x"), ("  x\n", "x"), ("", None), (" \n", None), (None, None)]
)
def test_the_description_is_stripped_and_a_blank_one_is_none(description: str | None, expected: str | None) -> None:
    assert factories.plan(experiment_description=description).experiment_description == expected


def test_a_repeated_replicate_key_is_refused_naming_it() -> None:
    entry = factories.task_plan()
    with pytest.raises(ValidationError, match=f"replicate key {re.escape(entry.key.label)} twice"):
        factories.plan(tasks=[entry, entry])


def test_distinct_replicate_keys_load() -> None:
    first = factories.task_plan()
    second = factories.task_plan(key=first.key.model_copy(update={"replicate": 1}))
    assert len(factories.plan(tasks=[first, second]).tasks) == 2
