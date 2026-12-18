"""Every float field of an input model refuses NaN and Inf: FiniteFloat, or both bounds (ADR 0014)."""

from __future__ import annotations

import importlib
import inspect
import pkgutil
from collections.abc import Iterator
from typing import Any

from pydantic import BaseModel

import coder_eval.schema.inputs


_OPAQUE_JSON = "pydantic.types.JsonValue"


def _input_models() -> Iterator[type[BaseModel]]:
    package = coder_eval.schema.inputs
    for info in pkgutil.walk_packages(package.__path__, f"{package.__name__}."):
        module = importlib.import_module(info.name)
        for _, cls in inspect.getmembers(module, inspect.isclass):
            if issubclass(cls, BaseModel) and cls.__module__ == module.__name__:
                yield cls


def _is_finite(node: dict[str, Any]) -> bool:
    bounded = ("ge" in node or "gt" in node) and ("le" in node or "lt" in node)
    return node.get("allow_inf_nan") is False or bounded


def _open_floats(node: Any, path: str, owner: type[BaseModel]) -> Iterator[str]:
    if isinstance(node, dict):
        if node.get("type") == "model" and node.get("cls") is not owner:
            return
        if str(node.get("ref", "")).startswith(_OPAQUE_JSON):
            return
        if node.get("type") == "float" and not _is_finite(node):
            yield path
        if node.get("type") == "model-fields":
            for name, field in node["fields"].items():
                yield from _open_floats(field, f"{path}.{name}", owner)
            return
        for value in node.values():
            yield from _open_floats(value, path, owner)
    elif isinstance(node, list | tuple):
        for item in node:
            yield from _open_floats(item, path, owner)


def test_no_input_float_accepts_nan_or_inf() -> None:
    open_fields = sorted(
        {path for m in _input_models() for path in _open_floats(m.__pydantic_core_schema__, m.__qualname__, m)}
    )
    assert open_fields == []
