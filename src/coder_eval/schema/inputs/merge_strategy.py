"""How one config field merges across the five resolution layers, declared on the field itself.

A list or a scalar merges ``replace``, a nested model or a free-form ``dict`` merges ``deep``;
:func:`AppendField` marks a list that concatenates. The mark rides on the Pydantic ``FieldInfo``
through ``json_schema_extra`` and :func:`merge_strategy_of` reads it back.
"""

from __future__ import annotations

import types
from typing import Annotated, Any, Literal, TypeIs, Union, get_args, get_origin

from pydantic import BaseModel, Field
from pydantic.fields import FieldInfo


MERGE_STRATEGY_KEY = "x_merge_strategy"
"""``json_schema_extra`` key under which a field's explicit merge strategy lives."""

APPEND_ORDER_KEY = "x_merge_append_order"
"""``json_schema_extra`` key for an ``append`` field's contribution order."""

MergeStrategy = Literal["deep", "append", "replace"]
"""``deep`` = recurse (per field for a nested model, recursively for a free-form dict);
``append`` = concatenate lists in layer order; ``replace`` = the last layer wins."""

AppendOrder = Literal["forward", "reverse"]
"""For an ``append`` field: ``forward`` concatenates in layer order (lowest precedence first);
``reverse`` puts each higher layer's items first, which is what ``post_run`` needs so an
experiment's cleanup runs after the task's."""


def AppendField(*, order: AppendOrder = "forward", **kwargs: Any) -> Any:  # noqa: N802
    """A ``Field(...)`` for a list that concatenates across the layers (strategy ``append``).

    ``order`` is the contribution order. A caller's own ``json_schema_extra`` is merged, not replaced.
    """
    extra = dict(kwargs.pop("json_schema_extra", {}) or {})
    extra[MERGE_STRATEGY_KEY] = "append"
    if order != "forward":
        extra[APPEND_ORDER_KEY] = order
    return Field(json_schema_extra=extra, **kwargs)


def append_order_of(field_info: FieldInfo) -> AppendOrder:
    """An ``append`` field's contribution order, ``forward`` when it declares none.

    Raises:
        ValueError: the field carries an order outside ``AppendOrder``.
    """
    extra = field_info.json_schema_extra
    if isinstance(extra, dict) and APPEND_ORDER_KEY in extra:
        order = extra[APPEND_ORDER_KEY]
        if not _is_append_order(order):
            raise ValueError(f"invalid append order {order!r}; expected one of {get_args(AppendOrder)}")
        return order
    return "forward"


def merge_strategy_of(field_info: FieldInfo) -> MergeStrategy:
    """The field's explicit strategy when it declares one, else the type-aware default.

    Raises:
        ValueError: the field carries a strategy outside ``MergeStrategy``.
    """
    extra = field_info.json_schema_extra
    if isinstance(extra, dict) and MERGE_STRATEGY_KEY in extra:
        strategy = extra[MERGE_STRATEGY_KEY]
        if not _is_merge_strategy(strategy):
            raise ValueError(f"invalid merge strategy {strategy!r}; expected one of {get_args(MergeStrategy)}")
        return strategy
    return _default_strategy_for(field_info.annotation)


def _is_append_order(value: object) -> TypeIs[AppendOrder]:
    return value in get_args(AppendOrder)


def _is_merge_strategy(value: object) -> TypeIs[MergeStrategy]:
    return value in get_args(MergeStrategy)


def _default_strategy_for(annotation: Any) -> MergeStrategy:
    models, is_free_form_dict = classify_annotation(annotation)
    return "deep" if (models or is_free_form_dict) else "replace"


def classify_annotation(annotation: Any) -> tuple[list[type[BaseModel]], bool]:
    """``(nested model types, is a free-form dict)`` for one field annotation.

    Unwraps ``Optional``, ``Annotated`` and unions, and collects the directly nested
    ``BaseModel`` subclasses a resolver can descend into. A ``dict[...]`` origin sets the
    free-form flag and stops the descent. A ``list[...]`` and a scalar are leaves.
    """
    if annotation is None:
        return [], False

    if hasattr(annotation, "__value__"):
        annotation = annotation.__value__
    if get_origin(annotation) is Annotated:
        annotation = get_args(annotation)[0]

    origin = get_origin(annotation)
    args = get_args(annotation) if origin in (Union, types.UnionType) else (annotation,)

    models: list[type[BaseModel]] = []
    is_free_form_dict = False
    for raw in args:
        arg = raw.__value__ if hasattr(raw, "__value__") else raw
        if get_origin(arg) is Annotated:
            arg = get_args(arg)[0]
        arg_origin = get_origin(arg)
        if arg_origin is dict or arg is dict:
            is_free_form_dict = True
        elif arg_origin in (Union, types.UnionType):
            sub_models, sub_dict = classify_annotation(arg)
            models.extend(sub_models)
            is_free_form_dict = is_free_form_dict or sub_dict
        elif arg_origin is None and isinstance(arg, type) and issubclass(arg, BaseModel):
            models.append(arg)
    return models, is_free_form_dict
