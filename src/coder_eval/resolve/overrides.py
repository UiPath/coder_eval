"""Layer 5: ``-D path=value`` and the two surviving flag aliases.

A thin wrapper over :mod:`coder_eval.resolve.merge`. It parses a scalar, groups dotted overrides
into one nested patch per root, and calls :func:`resolve_root` with a lineage-silent seed of the
already-resolved model plus the ``-D`` patch — so a field merges under the same strategy at
layer 5 as at the variant layer.

Typer-free on purpose: the CLI wraps :class:`OverrideError` at its boundary.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, cast

import yaml
from pydantic import ValidationError

from coder_eval.resolve.merge import (
    ALLOWED_OVERRIDE_ROOTS,
    Layer,
    MergeError,
    RootName,
    removed_key_hint,
    resolve_root,
    validate_paths,
)
from coder_eval.schema.inputs.agent_config import BaseAgentConfig, kind_configs, parse_agent_config
from coder_eval.schema.inputs.sandbox import SandboxConfig
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.plan import LineageEntry


_YAML_TRUTHY_ALIASES = frozenset({"y", "n", "yes", "no", "on", "off"})
"""YAML 1.1 aliases PyYAML coerces to ``bool``. They stay strings, so ``-D agent.model=on`` does
not silently become ``True``."""


class OverrideError(ValueError):
    """A malformed or schema-invalid ``-D`` override."""


def parse_scalar(value: str) -> Any:
    """YAML-load one scalar, keeping the YAML-1.1 truthy aliases as strings.

    Canonical ``true``/``false`` coerce normally.

    Raises:
        OverrideError: the value is not valid YAML.
    """
    try:
        parsed = yaml.safe_load(value)
    except yaml.YAMLError as e:
        raise OverrideError(f"value is not valid YAML: {e}") from e
    if isinstance(parsed, bool) and value.strip().lower() in _YAML_TRUTHY_ALIASES:
        parsed = value
    return parsed


def parse_override(raw: str) -> tuple[str, Any]:
    """Split ``path=value`` on the first ``=``.

    Raises:
        OverrideError: there is no ``=``, or the path is empty.
    """
    if "=" not in raw:
        raise OverrideError(f"override must be PATH=VALUE, got: {raw!r}")
    path, _, value = raw.partition("=")
    path = path.strip()
    if not path:
        raise OverrideError(f"override path cannot be empty: {raw!r}")
    return path, parse_scalar(value)


def build_overrides(
    *,
    model: str | None = None,
    driver: str | None = None,
    agent_type: str | None = None,
    set_overrides: Sequence[str] = (),
) -> dict[str, Any]:
    """Fold the alias flags and every ``-D`` entry into one validated override map.

    ``--model`` and ``--driver`` are the only surviving aliases; each is exactly its dotted
    path. A path set twice is a hard error rather than a silent last-wins. ``agent_type`` is
    ``--type``; it is read only when a path is refused, to name an uninstalled kind's extra.

    Raises:
        OverrideError: a malformed entry, a collision between two sources, an ``agent.<field>``
            for a kind that is not installed (the message names its extra), or an unknown path.
    """
    overrides: dict[str, Any] = {}
    sources: dict[str, str] = {}

    def _add_alias(path: str, value: Any, flag: str) -> None:
        overrides[path] = value
        sources[path] = flag

    if model is not None:
        _add_alias("agent.model", model, "--model")
    if driver is not None:
        _add_alias("sandbox.driver", driver, "--driver")

    for raw in set_overrides:
        path, value = parse_override(raw)
        if path in sources:
            prior = sources[path]
            if prior == "-D":
                raise OverrideError(f"{path!r} set by -D more than once; specify it once")
            raise OverrideError(f"{path!r} set by both {prior} and -D; specify it once")
        overrides[path] = value
        sources[path] = "-D"

    try:
        validate_paths(list(overrides))
    except MergeError as e:
        _refuse_an_uninstalled_kind(overrides, agent_type)
        raise OverrideError(str(e)) from e

    return overrides


def _refuse_an_uninstalled_kind(overrides: Mapping[str, Any], agent_type: str | None) -> None:
    """Raise :func:`parse_agent_config`'s unknown-kind error when an ``agent.<field>`` targets a
    kind that is not installed, so the error names the extra and not the unknown field.

    Raises:
        OverrideError: the kind is a string that names no installed kind.
    """
    if not any(path.startswith("agent.") and path != "agent.type" for path in overrides):
        return
    kind = overrides.get("agent.type", agent_type)
    if isinstance(kind, str) and kind not in kind_configs():
        try:
            parse_agent_config(type=kind)
        except ValueError as e:
            raise OverrideError(str(e)) from e


def _assign_nested(patch: dict[str, Any], segments: list[str], value: Any) -> None:
    """Set ``patch[seg0][seg1]... = value``, creating the intermediate dicts.

    Two ``-D`` entries sharing a prefix merge into one nested patch.
    """
    cursor = patch
    for seg in segments[:-1]:
        nxt = cursor.get(seg)
        if not isinstance(nxt, dict):
            nxt = {}
            cursor[seg] = nxt
        cursor = nxt
    cursor[segments[-1]] = value


def cli_agent_type(overrides: Mapping[str, Any], agent_type: str | None) -> str | None:
    """The kind layer 5 selects: an explicit ``-D agent.type`` beats ``--type``."""
    kind = overrides.get("agent.type", agent_type)
    return None if kind is None else str(kind)


def _refuse_fields_the_kind_lacks(kind: str | None, agent_patch: Mapping[str, Any]) -> None:
    """Reject a ``-D agent.<field>`` that the becoming kind's config does not declare.

    A field of `BaseAgentConfig` is never refused: every kind declares it, and with no kind there
    is no config class to ask. A field no kind declares is left to the merge, which refuses it
    with its did-you-mean message (on the CLI path `validate_paths` has refused it already).

    Raises:
        OverrideError: the kind's config has no such field; the message is the kind's hint for a key it
            removed, else it names the kinds that do.
    """
    installed = kind_configs()
    config_class = installed.get(kind) if kind is not None else None
    for field in agent_patch:
        if field in BaseAgentConfig.model_fields or (config_class is not None and field in config_class.model_fields):
            continue
        if config_class is not None and (hint := removed_key_hint(field, [config_class])) is not None:
            raise OverrideError(hint)
        supporting = ", ".join(sorted(k for k, c in installed.items() if field in c.model_fields))
        if not supporting:
            continue
        where = "no agent type is set" if kind is None else f"the {kind!r} agent config"
        raise OverrideError(f"agent.{field} is not a field of {where}; it is supported by: {supporting}.")


def apply_overrides(
    task: TaskDefinition,
    overrides: Mapping[str, Any],
    *,
    agent_type: str | None = None,
    lineage: dict[str, LineageEntry] | None = None,
) -> None:
    """Apply layer-5 overrides onto a resolved task, in place.

    Each affected root resolves through :func:`resolve_root` with a lineage-silent seed of the
    already-resolved model, so the layers-1-4 provenance for a field ``-D`` does not touch
    survives. ``agent_type`` is injected as the agent patch's ``type`` unless ``-D agent.type``
    already set one, and records ``"--type"`` as its detail.

    Raises:
        OverrideError: an unknown root or key, or a value the root's model rejects.
        ValueError: the task carries no agent config.
    """
    patches: dict[RootName, dict[str, Any]] = {root: {} for root in ALLOWED_OVERRIDE_ROOTS}
    for path, value in overrides.items():
        root, _, rest = path.partition(".")
        if root not in patches:
            raise OverrideError(f"unknown override root {root!r}; allowed roots: {', '.join(ALLOWED_OVERRIDE_ROOTS)}")
        _assign_nested(patches[root], rest.split("."), value)
    agent_patch, rl_patch, sandbox_patch = patches["agent"], patches["run_limits"], patches["sandbox"]

    agent_detail: Mapping[str, str] | None = None
    if agent_type is not None and "type" not in agent_patch:
        agent_patch["type"] = agent_type
        agent_detail = {"agent.type": "--type"}

    if agent_patch:
        if task.agent is None:
            raise ValueError(f"Task '{task.task_id}' has no agent config")
        becoming = cli_agent_type(overrides, agent_type) or task.agent.type
        _refuse_fields_the_kind_lacks(becoming, agent_patch)
        # exclude_unset: switching the subclass via --type must not drag subclass-only
        # defaults into a model that forbids them.
        task.agent = _resolve(
            "agent", task.agent.model_dump(exclude_unset=True), agent_patch, detail=agent_detail, lineage=lineage
        )

    if rl_patch:
        seed = task.run_limits.model_dump(exclude_unset=True) if task.run_limits else {}
        task.run_limits = _resolve("run_limits", seed, rl_patch, detail=None, lineage=lineage)

    if sandbox_patch:
        # A full dump: the resolved sandbox already folded layers 1-4, including its append
        # fields, so it is the authoritative base to patch onto.
        # The seed is a full dump, so the merge is never empty and never resolves to None.
        resolved = _resolve("sandbox", task.sandbox.model_dump(), sandbox_patch, detail=None, lineage=lineage)
        task.sandbox = cast(SandboxConfig, resolved)


def _resolve(
    root: RootName,
    seed_patch: dict[str, Any],
    cli_patch: dict[str, Any],
    *,
    detail: Mapping[str, str] | None,
    lineage: dict[str, LineageEntry] | None,
) -> Any:
    """:func:`resolve_root` over a lineage-silent seed plus the recording ``-D`` layer.

    Both failure modes re-raise as :class:`OverrideError`, so the layer stays CLI-free and an
    unknown key and a bad value read alike.
    """
    layers = [
        Layer(source="cli", patch=seed_patch, record_lineage=False),
        Layer(source="cli", patch=cli_patch, detail=detail),
    ]
    try:
        return resolve_root(root, layers, lineage=lineage)
    except MergeError as e:
        raise OverrideError(str(e)) from e
    except ValidationError as e:
        raise OverrideError(_format_validation_error(root, e)) from e


def _format_validation_error(root: RootName, exc: ValidationError) -> str:
    """Condense a Pydantic error into one path-prefixed ``-D`` line per problem."""
    parts: list[str] = []
    for err in exc.errors():
        leaf = ".".join(str(p) for p in err["loc"])
        path = f"{root}.{leaf}" if leaf else root
        msg = err.get("msg", "invalid value")
        if "input" in err:
            parts.append(f"-D {path}: {msg} (got {err['input']!r})")
        else:
            parts.append(f"-D {path}: {msg}")
    return "; ".join(parts) if parts else f"invalid -D override for {root!r}: {exc}"
