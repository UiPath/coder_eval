"""The one generic config-merge resolver.

One implementation merges any of the three ``-D``-reachable roots (``agent`` / ``run_limits`` /
``sandbox``) across an ordered list of partial-dict :class:`Layer` records, applying each field's
declared strategy uniformly at every layer. Both the layers-1-4 path and the layer-5 path call
:func:`resolve_root`, so a field merges identically whichever layer supplied it — that
value-equality is the unification invariant.

The walk validates *paths* (an unknown key raises :class:`MergeError` with a did-you-mean) and
emits dotted lineage as a side effect; *value* validation stays in Pydantic, via the
reconstruction :func:`resolve_root` does.
"""

from __future__ import annotations

import copy
import difflib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, get_args, overload

from pydantic import BaseModel
from pydantic.fields import FieldInfo

from coder_eval.schema.inputs.agent_config import (
    BaseAgentConfig,
    kind_configs,
    parse_agent_config,
)
from coder_eval.schema.inputs.base import Input
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.inputs.merge_strategy import (
    AppendOrder,
    MergeStrategy,
    append_order_of,
    classify_annotation,
    merge_strategy_of,
)
from coder_eval.schema.inputs.sandbox import SandboxConfig
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.plan import LineageEntry, LineageSource


RootName = Literal["agent", "run_limits", "sandbox"]

ALLOWED_OVERRIDE_ROOTS: tuple[RootName, ...] = get_args(RootName)


class MergeError(ValueError):
    """An unknown ``-D`` path or nested key during the merge walk.

    ``suggestion`` carries the closest known field name, so the CLI boundary can surface a
    "did you mean?" hint.
    """

    def __init__(self, message: str, *, suggestion: str | None = None) -> None:
        super().__init__(message)
        self.suggestion = suggestion


@dataclass(frozen=True)
class Layer:
    """One precedence layer fed to :func:`merge_layers`.

    ``patch`` is a partial nested dict. ``detail`` becomes the lineage ``source_detail``: one
    string for every key this layer sets, or a mapping of dotted path to detail for per-key
    provenance. With ``detail`` unset and ``source == "cli"`` it derives as ``"-D <root>.<path>"``.
    ``record_lineage=False`` (the layer-5 value seed) contributes values and writes no lineage,
    so a lower layer's provenance for an untouched key survives.
    """

    source: LineageSource
    patch: Mapping[str, Any]
    detail: str | Mapping[str, str] | None = None
    record_lineage: bool = True


def _root_model_types(root: str) -> tuple[type[BaseModel], ...]:
    """The concrete model types a root resolves to.

    ``agent`` is every installed kind config plus :class:`BaseAgentConfig`, so a kind-only field
    such as ``sdk_options`` is recognised for ``-D`` validation and did-you-mean. ``run_limits``
    and ``sandbox`` derive from :class:`TaskDefinition`.

    Raises:
        MergeError: ``root`` is not one of :data:`ALLOWED_OVERRIDE_ROOTS`.
    """
    if root not in ALLOWED_OVERRIDE_ROOTS:
        raise MergeError(f"unknown override root {root!r}; allowed roots: {', '.join(ALLOWED_OVERRIDE_ROOTS)}")
    if root == "agent":
        models: list[type[BaseModel]] = [*kind_configs().values(), BaseAgentConfig]
    else:
        annotation = TaskDefinition.model_fields[root].annotation
        models, _is_free_form_dict = classify_annotation(annotation)
    seen: set[type[BaseModel]] = set()
    deduped = [m for m in models if not (m in seen or seen.add(m))]
    return tuple(deduped)


def removed_key_hint(key: str, models: Iterable[type]) -> str | None:
    """The hint of the first `Input` model in ``models`` whose ``removed_keys`` holds ``key``, else ``None``."""
    return next((m.removed_keys[key] for m in models if issubclass(m, Input) and key in m.removed_keys), None)


def unknown_key_error(segment: str, model_types: Sequence[type[BaseModel]], context: str) -> MergeError:
    """The error for ``segment`` unknown under ``context``: a removed key's hint, else the closest field.

    The hint comes from a model of ``model_types`` that is not a kind config: the caller does not know
    the kind, so a kind's hint would answer for every kind. In the merge walk of the
    ``agent`` root, a key that another installed kind has as a field passes. It is refused when the kind
    is known: by `resolve/overrides.py` for ``-D``, and by the kind's config for an ``agent`` dict, which
    drops a ``null`` of a key that the kind removed.
    """
    kinds = set(kind_configs().values())
    if (removed := removed_key_hint(segment, [m for m in model_types if m not in kinds])) is not None:
        return MergeError(removed)
    known = sorted({name for m in model_types for name in m.model_fields})
    suggestion = difflib.get_close_matches(segment, known, n=1)
    hint = f"; did you mean {suggestion[0]!r}?" if suggestion else ""
    return MergeError(
        f"unknown field {segment!r} under {context!r}{hint}", suggestion=suggestion[0] if suggestion else None
    )


def _matching_models(key: str, models: Sequence[type[BaseModel]], context: str) -> tuple[type[BaseModel], ...]:
    """Every model in ``models`` that declares ``key``, in order.

    Raises:
        MergeError: no model declares ``key``.
    """
    matching = tuple(m for m in models if key in m.model_fields)
    if not matching:
        raise unknown_key_error(key, models, context)
    return matching


def _field_of(key: str, models: Sequence[type[BaseModel]], context: str) -> FieldInfo:
    """The ``key`` field of the first model in ``models`` that declares it.

    Raises:
        MergeError: no model declares ``key``.
    """
    return _matching_models(key, models, context)[0].model_fields[key]


def _deep_dict_merge(base: dict[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    """Merge two dicts recursively: a nested dict merges, every other value replaces.

    The result shares no structure with either input, so a caller may mutate it without leaking
    back into a patch reused across rows or layers.
    """
    result: dict[str, Any] = {
        k: (_deep_dict_merge(v, {}) if isinstance(v, dict) else copy.deepcopy(v)) for k, v in base.items()
    }
    for key, value in patch.items():
        existing = result.get(key)
        if isinstance(existing, dict) and isinstance(value, dict):
            result[key] = _deep_dict_merge(existing, value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _merge_value(
    strategy: MergeStrategy,
    annotation: Any,
    key: str,
    base_val: Any,
    new_val: Any,
    context: str,
    append_order: AppendOrder = "forward",
) -> Any:
    """Merge one field's value per its ``strategy``, never mutating an input.

    Raises:
        MergeError: an append-strategy field received a non-list, or a nested key is unknown.
    """
    if strategy == "append":
        if new_val is None:
            return base_val
        if not isinstance(new_val, list):
            raise MergeError(
                f"expected a list for append-strategy field {context}.{key!r}, got {type(new_val).__name__}"
            )
        existing = base_val if isinstance(base_val, list) else []
        if append_order == "reverse":
            return list(new_val) + list(existing)
        return list(existing) + list(new_val)

    if strategy == "deep":
        child_models, _is_free_form_dict = classify_annotation(annotation)
        if child_models:
            if not isinstance(new_val, dict):
                return new_val
            base_dict = base_val if isinstance(base_val, dict) else {}
            return _merge_dict_by_model(base_dict, new_val, tuple(child_models), f"{context}.{key}")
        if isinstance(new_val, dict):
            base_dict = base_val if isinstance(base_val, dict) else {}
            return _deep_dict_merge(base_dict, new_val)
        return new_val

    return new_val


def _merge_dict_by_model(
    base: Mapping[str, Any],
    patch: Mapping[str, Any],
    model_types: tuple[type[BaseModel], ...],
    context: str,
) -> dict[str, Any]:
    """Merge two nested-model dicts field by field, each under its own strategy."""
    result: dict[str, Any] = dict(base)
    for key, value in patch.items():
        field_info = _field_of(key, model_types, context)
        strategy = merge_strategy_of(field_info)
        result[key] = _merge_value(
            strategy, field_info.annotation, key, result.get(key), value, context, append_order_of(field_info)
        )
    return result


def _detail_for(layer: Layer, full_path: str) -> str | None:
    """The ``source_detail`` for one dotted path under this layer."""
    d = layer.detail
    if isinstance(d, Mapping):
        mapped = d.get(full_path)
        if mapped is not None:
            return mapped
    elif d is not None:
        return d
    if layer.source == "cli":
        return f"-D {full_path}"
    return None


def _record_lineage(
    lineage: dict[str, LineageEntry],
    root: str,
    key: str,
    strategy: MergeStrategy,
    annotation: Any,
    layer_value: Any,
    merged_value: Any,
    layer: Layer,
) -> None:
    """Write dotted lineage for one field a layer just set.

    ``replace``/``append`` write one entry at ``root.key``; a deep dict writes one entry per
    top-level sub-key the layer set; a deep model writes one coarse entry at ``root.key``.
    """
    if strategy == "deep":
        child_models, _is_free_form_dict = classify_annotation(annotation)
        if not child_models and isinstance(layer_value, dict):
            for subkey, subval in layer_value.items():
                path = f"{key}.{subkey}"
                lineage[f"{root}.{path}"] = LineageEntry(
                    value=subval, source=layer.source, source_detail=_detail_for(layer, f"{root}.{path}")
                )
            return
        lineage[f"{root}.{key}"] = LineageEntry(
            value=merged_value, source=layer.source, source_detail=_detail_for(layer, f"{root}.{key}")
        )
        return
    recorded = merged_value if strategy == "append" else layer_value
    lineage[f"{root}.{key}"] = LineageEntry(
        value=recorded, source=layer.source, source_detail=_detail_for(layer, f"{root}.{key}")
    )


NULL_IS_ABSENT = frozenset({"permission_mode"})
"""Keys whose ``null`` in any layer means "not set here", so a lower layer's value or
the kind's default applies; a ``null`` never clears them to the field default."""


def merge_layers(
    model_types: tuple[type[BaseModel], ...],
    layers: Sequence[Layer],
    *,
    lineage_root: str,
    lineage: dict[str, LineageEntry] | None = None,
) -> dict[str, Any]:
    """Apply each field's strategy across ``layers`` in order, recording lineage as it goes.

    Returns the merged nested dict for the root's constructor; it does not construct, so the
    caller reconstructs and Pydantic re-validates the values. Inputs are never mutated. A key in
    `NULL_IS_ABSENT` whose patch value is ``None`` is skipped, with no lineage, in every layer.

    Raises:
        MergeError: a layer sets a key no member model declares.
    """
    accum: dict[str, Any] = {}
    for layer in layers:
        for key, value in layer.patch.items():
            if value is None and key in NULL_IS_ABSENT:
                continue
            field_info = _field_of(key, model_types, lineage_root)
            strategy = merge_strategy_of(field_info)
            accum[key] = _merge_value(
                strategy, field_info.annotation, key, accum.get(key), value, lineage_root, append_order_of(field_info)
            )
            if lineage is not None and layer.record_lineage:
                _record_lineage(lineage, lineage_root, key, strategy, field_info.annotation, value, accum[key], layer)
    return accum


@overload
def resolve_root(
    root: Literal["agent"], layers: Sequence[Layer], *, lineage: dict[str, LineageEntry] | None = ...
) -> BaseAgentConfig: ...


@overload
def resolve_root(
    root: Literal["run_limits"], layers: Sequence[Layer], *, lineage: dict[str, LineageEntry] | None = ...
) -> RunLimits | None: ...


@overload
def resolve_root(
    root: Literal["sandbox"], layers: Sequence[Layer], *, lineage: dict[str, LineageEntry] | None = ...
) -> SandboxConfig | None: ...


def _refuse_unknown_kind(layers: Sequence[Layer]) -> None:
    """Raise :func:`parse_agent_config`'s unknown-kind error for the ``type`` the merge would give."""
    agent_type = next((layer.patch["type"] for layer in reversed(layers) if "type" in layer.patch), None)
    if isinstance(agent_type, str) and agent_type not in kind_configs():
        parse_agent_config(type=agent_type)


def resolve_root(
    root: RootName,
    layers: Sequence[Layer],
    *,
    lineage: dict[str, LineageEntry] | None = None,
) -> BaseModel | None:
    """:func:`merge_layers`, then reconstruct through the root's constructor.

    The one merge-and-build entry point both resolution paths call, so value validation always
    happens in the model. Returns ``None`` when no layer set anything for ``run_limits`` or
    ``sandbox``; ``agent`` always builds.

    Raises:
        MergeError: an unknown root or key.
        LookupError: no agent kind is installed.
        ValueError: ``agent.type`` names no installed kind; raised before an unknown key, so the
            message names the extra that installs the kind.
        ValidationError: the merged values are invalid for the root's model.
    """
    model_types = _root_model_types(root)
    if root == "agent":
        _refuse_unknown_kind(layers)
    merged = merge_layers(model_types, layers, lineage_root=root, lineage=lineage)
    if root == "agent":
        return parse_agent_config(**merged)
    if root == "run_limits":
        return RunLimits(**merged) if merged else None
    return SandboxConfig(**merged) if merged else None


def validate_paths(paths: Sequence[str]) -> None:
    """Validate dotted ``-D`` paths against the root schemas, without values.

    Raises:
        MergeError: an unknown root or field, a path naming only a root, or a segment past a
            scalar or list leaf.
    """
    for path in paths:
        _validate_path(path)


def _validate_path(path: str) -> None:
    segments = path.split(".")
    root = segments[0]
    model_types = _root_model_types(root)
    rest = segments[1:]
    if not rest:
        raise MergeError(f"override path {path!r} must target a field under {root!r}, not the root itself")
    context = root
    for i, segment in enumerate(rest):
        child_models: list[type[BaseModel]] = []
        is_free_form_dict = False
        for m in _matching_models(segment, model_types, context):
            sub_models, sub_dict = classify_annotation(m.model_fields[segment].annotation)
            child_models.extend(sub_models)
            is_free_form_dict = is_free_form_dict or sub_dict
        if is_free_form_dict:
            return
        if i == len(rest) - 1:
            return
        if not child_models:
            raise MergeError(f"cannot descend into {segment!r} under {context!r}: it is a scalar or list leaf")
        model_types = tuple(child_models)
        context = f"{context}.{segment}"
