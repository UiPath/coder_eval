"""The criterion models that plugins add, and the validator that opens the ``SuccessCriterion`` union to them.

The criterion registry installs the models of the ``coder_eval.criteria`` entry points here, as the
harness registry installs the kind configs. A process that imported ``schema`` alone reads the
built-in types only.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, get_args

from pydantic import GetCoreSchemaHandler, GetJsonSchemaHandler
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema, PydanticCustomError, core_schema

from coder_eval.schema.inputs.agent_config import package_extras
from coder_eval.schema.inputs.criteria.base import BaseSuccessCriterion


_PLUGIN_MODELS: dict[str, type[BaseSuccessCriterion]] = {}
"""Criterion type -> its plugin model, installed by the criterion registry. Never written by hand."""


def install_criterion_models(models: Mapping[str, type[BaseSuccessCriterion]]) -> None:
    """Make exactly ``models`` the plugin types a task may declare; an earlier set is replaced."""
    _PLUGIN_MODELS.clear()
    _PLUGIN_MODELS.update(models)


UNKNOWN_CRITERION_TYPE = "unknown_criterion_type"
"""The Pydantic error type of a criterion whose package is not installed."""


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
    extras = ", ".join(package_extras())
    return PydanticCustomError(
        UNKNOWN_CRITERION_TYPE,
        "unknown criterion type '{tag}'; the installed types are {known}. Another type needs the package that "
        + "registers it{extras}",
        {
            "tag": tag,
            "known": ", ".join(sorted({*builtin, *_PLUGIN_MODELS})),
            "extras": f" (the coder-eval extras are {extras})" if extras else "",
        },
    )
