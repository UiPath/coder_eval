"""The base of every input model: closed to unknown keys, a removed key names its fix, and a bool is never
a number."""

from __future__ import annotations

import functools
import types
from collections.abc import Mapping
from typing import Annotated, Any, ClassVar, Literal, Union, get_args, get_origin

from pydantic import BaseModel, ConfigDict, ValidationError, model_validator
from pydantic_core import InitErrorDetails, PydanticCustomError


def _leaves(annotation: object) -> tuple[object, ...]:
    """The members of ``annotation``, through ``Annotated`` and every union, as a flat tuple."""
    origin = get_origin(annotation)
    if origin is Annotated:
        return _leaves(get_args(annotation)[0])
    if origin in (Union, types.UnionType):
        return tuple(leaf for arg in get_args(annotation) for leaf in _leaves(arg))
    return (annotation,)


def _kinds(annotation: object) -> set[type]:
    """The plain classes ``annotation`` admits, a ``Literal``'s value types included; a generic adds none."""
    found: set[type] = set()
    for leaf in _leaves(annotation):
        if get_origin(leaf) is Literal:
            found.update(type(value) for value in get_args(leaf))
        elif isinstance(leaf, type):
            found.add(leaf)
    return found


def is_number(annotation: object) -> bool:
    """Whether ``annotation`` admits ``int`` or ``float`` and not ``bool``."""
    kinds = _kinds(annotation)
    return bool(kinds & {int, float}) and bool not in kinds


def is_number_map(annotation: object) -> bool:
    """Whether ``annotation`` admits a ``dict`` whose values are numbers, as `is_number` reads them."""
    return any(get_origin(leaf) is dict and is_number(get_args(leaf)[1]) for leaf in _leaves(annotation))


@functools.cache
def _number_fields(model: type[BaseModel]) -> tuple[frozenset[str], frozenset[str]]:
    """The names of ``model``'s number fields and of its number-map fields."""
    fields = model.model_fields
    return (
        frozenset(name for name, field in fields.items() if is_number(field.annotation)),
        frozenset(name for name, field in fields.items() if is_number_map(field.annotation)),
    )


def _bool_error(loc: tuple[str, ...], value: bool) -> InitErrorDetails:
    """The ``bool_not_number`` error for ``value`` at ``loc``."""
    return InitErrorDetails(
        type=PydanticCustomError(
            "bool_not_number",
            "Input should be a number, not a bool (YAML reads yes, no, on, off, true and false as bools)",
        ),
        loc=loc,
        input=value,
    )


class Input(BaseModel):
    """An input model. A key in ``removed_keys`` is refused with its own message.

    The refusal comes before field validation and before ``extra="forbid"``. A removed key whose
    value is ``null`` is dropped instead: a stored record may hold the field as ``null``, and that
    run must still load. Each class map that ``inherited_maps`` names, ``removed_keys`` among them,
    merges along the hierarchy. A bool in a number field, or in a value of a number-map field, is
    refused with a ``bool_not_number`` error that names the field.
    """

    model_config = ConfigDict(extra="forbid")

    inherited_maps: ClassVar[tuple[str, ...]] = ("removed_keys",)
    """The class maps that a subclass's own value extends rather than replaces: the subclass holds its
    bases' entries too, and its own entry wins for a key a base also names."""

    removed_keys: ClassVar[Mapping[str, str]] = {}

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        super().__pydantic_init_subclass__(**kwargs)
        for name in cls.inherited_maps:
            if name in vars(cls):
                merged: dict[str, Any] = {}
                for base in reversed(cls.__mro__):
                    merged.update(vars(base).get(name, {}))
                setattr(cls, name, types.MappingProxyType(merged))

    @model_validator(mode="before")
    @classmethod
    def _refuse_removed_keys(cls, data: Any) -> Any:
        if isinstance(data, dict):
            for key, hint in cls.removed_keys.items():
                if key in data and data[key] is not None:
                    raise ValueError(hint)
            return {key: value for key, value in data.items() if key not in cls.removed_keys}
        return data

    @model_validator(mode="before")
    @classmethod
    def _refuse_bool_numbers(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        scalars, maps = _number_fields(cls)
        errors = [_bool_error((key,), data[key]) for key in sorted(scalars) if isinstance(data.get(key), bool)]
        errors += [
            _bool_error((key, name), value)
            for key in sorted(maps)
            if isinstance(data.get(key), dict)
            for name, value in data[key].items()
            if isinstance(value, bool)
        ]
        if errors:
            raise ValidationError.from_exception_data(cls.__name__, errors)
        return data
