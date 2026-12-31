"""The criterion models that plugins add, and the validator that opens the ``SuccessCriterion`` union to them.

The criterion registry installs the models of the ``coder_eval.criteria`` entry points here, as the
harness registry installs the kind configs. A process that imported ``schema`` alone reads the
built-in types only.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, get_args

from pydantic import GetCoreSchemaHandler, GetJsonSchemaHandler
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema, PydanticCustomError, core_schema

from coder_eval.schema.inputs.agent_config import package_extras
from coder_eval.schema.inputs.criteria.base import BaseSuccessCriterion


_loaded = False
_PLUGIN_MODELS: dict[str, type[BaseSuccessCriterion]] = {}
"""Criterion type -> its plugin model, installed by the criterion registry. Never written by hand."""


_BROKEN: dict[str, str] = {}
"""Criterion type -> why its installed package did not load. Installed with `_PLUGIN_MODELS`."""


def install_criterion_models(
    models: Mapping[str, type[BaseSuccessCriterion]], *, broken: Mapping[str, str] = MappingProxyType({})
) -> None:
    """Make exactly ``models`` the plugin types a task may declare; an earlier set is replaced.

    ``broken`` gives the reason that each type whose package did not load is refused with.
    """
    global _loaded
    _loaded = True
    _PLUGIN_MODELS.clear()
    _PLUGIN_MODELS.update(models)
    _BROKEN.clear()
    _BROKEN.update(broken)


class OpenCriterion:
    """The annotation that validates a criterion as its built-in or its plugin model.

    The built-in union validates each type that no plugin registered, so its errors keep their
    ``<type>`` location. An unknown type is refused with the installed types and the extras.
    """

    def __get_pydantic_core_schema__(self, source: Any, handler: GetCoreSchemaHandler) -> CoreSchema:
        builtin = get_args(source)[0]
        names = tuple(model.model_fields["type"].default for model in get_args(get_args(builtin)[0]))

        def validate(value: Any, inner: core_schema.ValidatorFunctionWrapHandler) -> Any:
            tag = value.get("type") if isinstance(value, dict) else getattr(value, "type", None)
            if not isinstance(tag, str) or tag in names:
                return inner(value)
            model = _PLUGIN_MODELS.get(tag)
            if model is None:
                raise _unknown_type(tag, names)
            return model.model_validate(value)

        return core_schema.no_info_wrap_validator_function(
            validate, handler(builtin), serialization=core_schema.simple_ser_schema("any")
        )

    def __get_pydantic_json_schema__(self, schema: CoreSchema, handler: GetJsonSchemaHandler) -> JsonSchemaValue:
        """The built-in union, or an object whose ``type`` is not a built-in one: a plugin's own fields
        are in no schema of the core."""
        builtin = handler(schema)
        plugin = {
            "type": "object",
            "required": ["type", "description"],
            "properties": {"type": {"type": "string", "not": {"enum": sorted(builtin["discriminator"]["mapping"])}}},
        }
        return {"anyOf": [builtin, plugin]}


def _unknown_type(tag: str, builtin: tuple[str, ...]) -> PydanticCustomError:
    if tag in _BROKEN:
        return PydanticCustomError(
            "broken_criterion_type",
            "criterion type '{tag}' is installed, but its package did not load: {reason}",
            {"tag": tag, "reason": _BROKEN[tag]},
        )
    return PydanticCustomError(
        "unknown_criterion_type",
        "unknown criterion type '{tag}'; the installed types are {known}. Another type needs the package that "
        + "registers it{hint}",
        {
            "tag": tag,
            "known": ", ".join(sorted({*builtin, *_PLUGIN_MODELS})),
            "hint": _hint(),
        },
    )


def _hint() -> str:
    if not _loaded:
        return "; no package is loaded yet: call coder_eval.grading.registry.load_criteria() first"
    extras = ", ".join(package_extras())
    return f"; pip install 'coder-eval[<extra>]' installs one of the extras {extras}" if extras else ""
