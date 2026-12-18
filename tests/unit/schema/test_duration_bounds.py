"""Every duration field of an input model has a lower bound: a timeout of 0 or less can never pass."""

from __future__ import annotations

import importlib
import pkgutil
import re
import types
import typing
from collections.abc import Iterable

import annotated_types
from pydantic import BaseModel, Field

import coder_eval.schema.inputs
from coder_eval.schema.inputs.base import Input
from coder_eval.schema.inputs.criteria import RunCommandCriterion


_DURATION = re.compile(r"^timeout$|_timeout$|_seconds$")


def _input_models() -> set[type[BaseModel]]:
    package = coder_eval.schema.inputs
    for info in pkgutil.walk_packages(package.__path__, f"{package.__name__}."):
        importlib.import_module(info.name)
    found: set[type[BaseModel]] = set()
    pending: list[type[BaseModel]] = [Input]
    while pending:
        for sub in pending.pop().__subclasses__():
            if sub not in found:
                found.add(sub)
                pending.append(sub)
    return found


def _is_number(annotation: object) -> bool:
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        return any(_is_number(arg) for arg in typing.get_args(annotation) if arg is not type(None))
    return annotation in (int, float)


def _excludes_zero(item: object) -> bool:
    match item:
        case annotated_types.Ge(ge=bound):
            return bound > 0
        case annotated_types.Gt(gt=bound):
            return bound >= 0
        case _:
            return False


def unbounded_durations(models: Iterable[type[BaseModel]]) -> list[str]:
    """``Model.field`` for each number field named like a duration whose lower bound lets 0 through, sorted."""
    return sorted(
        f"{model.__qualname__}.{name}"
        for model in models
        for name, field in model.model_fields.items()
        if _DURATION.search(name)
        and _is_number(field.annotation)
        and not any(_excludes_zero(item) for item in field.metadata)
    )


def test_every_input_duration_has_a_lower_bound() -> None:
    models = _input_models()
    assert RunCommandCriterion in models
    assert unbounded_durations(models) == []


def test_an_unbounded_duration_fails_the_check() -> None:
    class Unbounded(BaseModel):
        turn_timeout: int | None = None
        wait_seconds: float = Field(default=1.0, gt=0)
        retry_seconds: int = Field(default=1, ge=1)
        idle_timeout: int = Field(default=1, ge=0)
        poll_seconds: float = Field(default=1.0, gt=-1)

    assert unbounded_durations([Unbounded]) == [
        f"test_an_unbounded_duration_fails_the_check.<locals>.Unbounded.{name}"
        for name in ("idle_timeout", "poll_seconds", "turn_timeout")
    ]
