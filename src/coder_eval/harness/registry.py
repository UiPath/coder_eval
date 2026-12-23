"""Every harness kind, loaded once from the ``coder_eval.harnesses`` entry points (arch#extension-spi).

The entry points are the one origin of the kind list: `registry()` memoises the classes and the
same load installs each `config_model` into `schema.inputs.agent_config`, so the schema map is a
projection and never a second hand-written list. A broken plugin is a named error, never skipped.
"""

from __future__ import annotations

import importlib.metadata
import inspect
from collections.abc import Mapping
from types import MappingProxyType
from typing import get_args

from pydantic import ValidationError

from coder_eval.harness.base import AdapterHarness, CliHarness, Harness
from coder_eval.kernel.entry_points import (
    SPI_VERSION,
    EntryPointError,
    EntryPoints,
    check_constructible,
    check_spi_version,
    load_group,
)
from coder_eval.schema.inputs.agent_config import BaseAgentConfig, install_kind_config, kind_configs
from coder_eval.schema.inputs.credentials import credential_names, is_credential_name
from coder_eval.schema.inputs.harness_contract import Enforcement, HarnessContract, ToolNameMap
from coder_eval.schema.settings import HarnessSettings, Settings, credential_fields, environment_names


HARNESS_GROUP = "coder_eval.harnesses"
"""The entry-point group a harness package registers its class in."""

DECLARED_CONTRACT_FIELDS = ("reports_cost", "stall_seconds", "honours_route")
"""The contract fields a plugin sets explicitly: each one's default silently turns off a guard."""

_BASES: tuple[type[Harness], ...] = (CliHarness, AdapterHarness)
"""The bases a harness builds on, exactly one each: they decide how the runner drives it."""

_HARNESSES: dict[str, type[Harness]] = {}
_VIEW: Mapping[str, type[Harness]] = MappingProxyType(_HARNESSES)
_loaded = False


class HarnessRegistryError(EntryPointError):
    """A harness package the registry cannot trust: it does not load, or it does not conform."""


def validate_registration(kind: str, harness_cls: type[Harness]) -> None:
    """Reject a class the runner and the resolver cannot trust with ``kind``.

    Args:
        kind: The entry-point name the class was registered under.
        harness_cls: The class the entry point loaded.

    Raises:
        HarnessRegistryError: the class names another kind, declares another SPI version, builds on
            not exactly one of `_BASES`, hosts in-process tools off `AdapterHarness` (nothing
            would relay them), leaves an abstract method unimplemented, declares a config class
            that is not a forbid-extras `BaseAgentConfig` whose ``type`` Literal names ``kind``,
            declares a 0.12 key in that class's ``legacy_unset_keys`` that is one of its fields or
            has no ``removed_keys`` hint, has no `HarnessContract`, leaves a
            `DECLARED_CONTRACT_FIELDS` field of it unset, declares a ``credential_variables`` name
            that does not read as a credential, carries a tool map that disagrees with its
            contract, gives the config class a ``permission_mode`` default its contract does not
            honour, declares a ``settings_model`` that is not a `HarnessSettings` or whose
            credential the redactor would not recognise, or cannot be constructed with no
            arguments, as the runner constructs it.
    """
    name = getattr(harness_cls, "__name__", repr(harness_cls))
    _check_identity(kind, harness_cls, name)
    _check_base(kind, harness_cls, name)
    _check_config_model(kind, harness_cls, name)
    _check_legacy_keys(kind, harness_cls, name)
    declared = getattr(harness_cls, "contract", None)
    _check_contract(
        kind, harness_cls, name, declared, what="declare `contract = HarnessContract(...)` as a class attribute"
    )
    _check_settings_model(kind, harness_cls, name)
    _check_constructible(kind, harness_cls, name)


def resolved_contract(
    harness_cls: type[Harness], config: BaseAgentConfig, settings: Settings, harness_settings: HarnessSettings | None
) -> HarnessContract:
    """The contract ``config`` runs under (`Harness.contract_for`), checked as registration checks the class
    constant and within it (ADR 0003#resolved-contract-stays-within-class).

    Returns the contract validated again, equal to what ``contract_for`` gave, so the copy that `plan`
    records reads back from `plan.json` unchanged.

    Raises:
        HarnessRegistryError: the result is no `HarnessContract`, fails a contract check of
            `validate_registration`, widens the class constant, or does not validate.
    """
    kind, name = harness_cls.kind, harness_cls.__name__
    given = harness_cls.contract_for(config, settings, harness_settings)
    contract = _check_contract(kind, harness_cls, name, given, what="make `contract_for` return a `HarnessContract`")
    _check_within_class(kind, name, harness_cls.contract, contract)
    try:
        return HarnessContract.model_validate(contract.model_dump())
    except ValidationError as error:
        raise HarnessRegistryError(
            f"harness kind {kind!r}: {name}.contract_for returned a contract that does not validate: {error}"
        ) from error


def _check_contract(
    kind: str, harness_cls: type[Harness], name: str, contract: object, *, what: str
) -> HarnessContract:
    """The checks of one contract, the class constant or a resolved one; ``what`` says what the class must do."""
    if not isinstance(contract, HarnessContract):
        raise HarnessRegistryError(
            f"harness kind {kind!r}: {name} must {what}, so the resolver knows which agent fields the harness "
            + "honours."
        )
    _check_declared_fields(kind, name, contract)
    _check_credential_variables(kind, name, contract)
    _check_tool_names(kind, harness_cls, name, contract)
    _check_permission_default(kind, harness_cls, contract)
    return contract


def _check_within_class(kind: str, name: str, declared: HarnessContract, resolved: HarnessContract) -> None:
    """A resolved contract names no credential, HOME file or SDK that the class constant does not."""
    prefix = f"harness kind {kind!r}: {name}.contract_for"
    if sorted(resolved.credential_variables) != sorted(declared.credential_variables):
        raise HarnessRegistryError(
            f"{prefix} gives credential_variables {list(resolved.credential_variables)}, the class contract "
            + f"{list(declared.credential_variables)}; a resolved contract may reorder these names, but not "
            + "add, drop or repeat one."
        )
    copied = {
        "home_files": (resolved.home_files, declared.home_files),
        "login_files": (resolved.login_files, declared.login_files),
    }
    for field, (given, allowed) in copied.items():
        added = sorted(set(given) - set(allowed))
        if added:
            raise HarnessRegistryError(
                f"{prefix} adds {field} {added} that the class contract does not declare; a resolved "
                + "contract may drop entries, but not add one."
            )
    if resolved.sdk_package != declared.sdk_package:
        raise HarnessRegistryError(
            f"{prefix} gives sdk_package {resolved.sdk_package!r}, the class contract "
            + f"{declared.sdk_package!r}; a resolved contract must keep it."
        )


def _check_declared_fields(kind: str, name: str, contract: HarnessContract) -> None:
    """Read ``model_fields_set``, never the value: ``stall_seconds=None`` set on purpose is declared."""
    missing = [field for field in DECLARED_CONTRACT_FIELDS if field not in contract.model_fields_set]
    if missing:
        raise HarnessRegistryError(
            f"harness kind {kind!r}: {name}'s contract does not set {missing}. Each default silently turns "
            + "off a guard (reports_cost=False refuses max_usd; stall_seconds=None disarms the stall watchdog; "
            + "honours_route=False gives the agent no route, so --backend never reaches its model calls). "
            + "Set reports_cost=..., stall_seconds=... and honours_route=... in HarnessContract(...); "
            + "stall_seconds=None disarms the watchdog."
        )


def _check_credential_variables(kind: str, name: str, contract: HarnessContract) -> None:
    """Each declared credential name reads as one, so the redactor sees it and `docker run` never
    carries it."""
    unread = [variable for variable in contract.credential_variables if not is_credential_name(variable)]
    if unread:
        raise HarnessRegistryError(
            f"harness kind {kind!r}: {name}'s contract declares credential_variables {unread} that do not read as "
            + "credentials (a *_KEY, *_TOKEN, *_SECRET or *_PASSWORD name), so the redactor would miss them and "
            + "docker run would pass them to the container by name."
        )


def _check_base(kind: str, harness_cls: type[Harness], name: str) -> None:
    """Exactly one base, in-process tools on `AdapterHarness` only, and no abstract method left.

    The class is never instantiated here.
    """
    bases = [base.__name__ for base in _BASES if issubclass(harness_cls, base)]
    if len(bases) != 1:
        allowed = ", ".join(base.__name__ for base in _BASES)
        raise HarnessRegistryError(
            f"harness kind {kind!r}: {name} must build on exactly one of {allowed}, got {bases or 'none'}."
        )
    if harness_cls.hosts_in_process_tools and not issubclass(harness_cls, AdapterHarness):
        raise HarnessRegistryError(
            f"harness kind {kind!r}: {name} hosts in-process tools but builds on {bases[0]}; only an "
            + "AdapterHarness relays a tool call, so set hosts_in_process_tools = False or build on AdapterHarness."
        )
    if inspect.isabstract(harness_cls):
        raise HarnessRegistryError(
            f"harness kind {kind!r}: {name} does not implement {sorted(harness_cls.__abstractmethods__)}."
        )


def _check_settings_model(kind: str, harness_cls: type[Harness], name: str) -> None:
    """A plugin's settings are a `HarnessSettings`, and every credential of it is redacted by name."""
    model = getattr(harness_cls, "settings_model", None)
    if model is None:
        return
    if not (isinstance(model, type) and issubclass(model, HarnessSettings)):
        raise HarnessRegistryError(
            f"harness kind {kind!r}: {name}.settings_model must be a HarnessSettings subclass, got {model!r}."
        )
    for field_name in sorted(credential_fields(model)):
        field = model.model_fields[field_name]
        names = environment_names(field_name, field)
        unread = [env_name for env_name in names if not is_credential_name(env_name)]
        if unread:
            raise HarnessRegistryError(
                f"harness kind {kind!r}: {model.__name__}.{field_name} is a credential, but its environment "
                + f"name(s) {unread} do not read as one (a *_KEY, *_TOKEN, *_SECRET or *_PASSWORD name), so "
                + "the redactor and the credential-free environment would miss it."
            )


def _check_constructible(kind: str, harness_cls: type[Harness], name: str) -> None:
    """The signature binds no arguments; the class is never instantiated, so no side effect runs."""
    check_constructible(
        harness_cls,
        subject=f"harness kind {kind!r}: {name}",
        error=HarnessRegistryError,
        hint=" Define `__init__(self)` and pass the decoder to `super().__init__(...)`.",
    )


def _check_identity(kind: str, harness_cls: type[Harness], name: str) -> None:
    declared = getattr(harness_cls, "kind", None)
    if declared != kind:
        raise HarnessRegistryError(
            f"harness kind {kind!r}: {name}.kind is {declared!r}. The entry-point name and the class "
            + "must name one kind, or a task resolves against a contract it never runs."
        )
    spi_version = getattr(harness_cls, "spi_version", None)
    check_spi_version(
        spi_version,
        subject=f"harness kind {kind!r}: {name}",
        package="harness",
        error=HarnessRegistryError,
        hint=f" Install a harness built for SPI {SPI_VERSION}, or a coder_eval that provides SPI {spi_version!r}.",
    )


def _check_tool_names(kind: str, harness_cls: type[Harness], name: str, contract: HarnessContract) -> None:
    """A tool map is present exactly when the contract enforces a tool list."""
    lists_enforced = Enforcement.ENFORCED in (contract.allowed_tools, contract.disallowed_tools)
    tool_names = getattr(harness_cls, "tool_names", None)
    has_map = isinstance(tool_names, ToolNameMap) if lists_enforced else tool_names is None
    if not has_map:
        raise HarnessRegistryError(
            f"harness kind {kind!r}: {name} must declare `tool_names = ToolNameMap(...)` exactly when its "
            + "contract enforces allowed_tools or disallowed_tools, and leave it None otherwise."
        )


def _check_config_model(kind: str, harness_cls: type[Harness], name: str) -> None:
    config_class = getattr(harness_cls, "config_model", None)
    if not (isinstance(config_class, type) and issubclass(config_class, BaseAgentConfig)):
        raise HarnessRegistryError(
            f"harness kind {kind!r}: {name}.config_model must be a BaseAgentConfig subclass, got {config_class!r}."
        )
    if config_class.model_config.get("extra") != "forbid":
        raise HarnessRegistryError(
            f"harness kind {kind!r}: config class {config_class.__name__} must keep extra='forbid', so an "
            + "unknown agent key in YAML is an error rather than silently dropped."
        )
    type_field = config_class.model_fields.get("type")
    literal_kinds = {str(arg) for arg in get_args(type_field.annotation)} if type_field is not None else set()
    if kind not in literal_kinds:
        raise HarnessRegistryError(
            f"harness kind {kind!r}: config class {config_class.__name__} must declare "
            + f"`type: Literal[{kind!r}]` (its `type` annotation admits {sorted(literal_kinds)})."
        )


def _check_legacy_keys(kind: str, harness_cls: type[Harness], name: str) -> None:
    """Each 0.12 key that `migrate` drops is not a field of the config class and has its hint."""
    config_class = harness_cls.config_model
    for key in config_class.legacy_unset_keys:
        is_field = key in config_class.model_fields
        if is_field or key not in config_class.removed_keys:
            raise HarnessRegistryError(
                f"harness kind {kind!r}: {name}'s config declares the 0.12 key {key!r}, which "
                + ("is a field" if is_field else "has no removed_keys hint")
                + "; migrate would drop a value the config holds, or a task author would get no hint."
            )


def _check_permission_default(kind: str, harness_cls: type[Harness], contract: HarnessContract) -> None:
    """The unset ``permission_mode`` is a mode the contract honours, or ``None`` when it honours none."""
    config_class = harness_cls.config_model
    default = config_class.model_fields["permission_mode"].default
    enforced = contract.permission_mode is Enforcement.ENFORCED
    honoured = contract.permission_modes or frozenset()
    if (default in honoured) if enforced else (default is None):
        return
    allowed = str(sorted(str(mode) for mode in honoured)) if enforced else "no mode (None)"
    shown = None if default is None else str(default)
    raise HarnessRegistryError(
        f"harness kind {kind!r}: config class {config_class.__name__} defaults permission_mode to {shown!r}, "
        + f"but its contract honours {allowed}. Override permission_mode's default in the config class, "
        + "so an unset field records what the harness does."
    )


def load_harnesses(*, entry_points: EntryPoints = importlib.metadata.entry_points) -> Mapping[str, type[Harness]]:
    """Discover, validate and install every harness in the ``coder_eval.harnesses`` group.

    Loading the same classes again is a no-op, so any caller may open with it. Nothing is
    registered when one entry point is bad: the whole group is loaded, validated and checked
    against what is already installed before either global moves.

    Args:
        entry_points: The discovery function, for tests that install a fake entry point.

    Returns:
        Kind name -> harness class, the same read-only mapping `registry()` returns.

    Raises:
        HarnessRegistryError: an entry point will not import, names no `Harness` subclass, two
            claim one kind, a class fails `validate_registration`, or a different class claims an
            already registered kind.
    """
    global _loaded
    loaded = load_group(HARNESS_GROUP, entry_points=entry_points, error=HarnessRegistryError)
    discovered: dict[str, type[Harness]] = {}
    for kind, entry in loaded.items():
        if not (isinstance(entry, type) and issubclass(entry, Harness)):
            raise HarnessRegistryError(
                f"harness kind {kind!r}: the entry point names {entry!r}, which is not a Harness subclass; "
                + "build on CliHarness or AdapterHarness."
            )
        validate_registration(kind, entry)
        discovered[kind] = entry
    _refuse_a_shadow(discovered)
    for kind, harness_cls in discovered.items():
        install_kind_config(kind, harness_cls.config_model)
    _HARNESSES.update(discovered)
    _loaded = True
    return _VIEW


def _refuse_a_shadow(discovered: Mapping[str, type[Harness]]) -> None:
    """Refuse the whole group before a single install, so a later refusal cannot half-apply it."""
    installed = kind_configs()
    for kind, harness_cls in discovered.items():
        registered = _HARNESSES.get(kind)
        if registered is not None and registered is not harness_cls:
            raise HarnessRegistryError(
                f"harness kind {kind!r} is already registered to {registered.__name__}; "
                + f"{harness_cls.__name__} cannot shadow it."
            )
        config_class = installed.get(kind)
        if config_class is not None and config_class is not harness_cls.config_model:
            raise HarnessRegistryError(
                f"harness kind {kind!r} is already installed with the config {config_class.__name__}; "
                + f"{harness_cls.config_model.__name__} cannot shadow it."
            )


def settings_models() -> dict[str, type[HarnessSettings]]:
    """Kind → its own settings model, for every registered kind that declares one."""
    return {
        kind: model for kind, harness_cls in registry().items() if (model := harness_cls.settings_model) is not None
    }


def model_credential_names() -> frozenset[str]:
    """Every model credential: a `Settings` credential, a name a registered kind declares in
    `HarnessContract.credential_variables`, and the environment name of a credential field of a
    registered kind's settings. Each one reaches a container only through a launch."""
    declared = (name for harness_cls in registry().values() for name in harness_cls.contract.credential_variables)
    settings = (
        env_name
        for model in settings_models().values()
        for field_name in credential_fields(model)
        for env_name in environment_names(field_name, model.model_fields[field_name])
    )
    return credential_names() | frozenset(declared) | frozenset(settings)


def harness_home_names() -> frozenset[str]:
    """The private HOME folders and files of every registered kind
    (`HarnessContract.private_home_names`), which a `working_dir` capture never copies out,
    whichever kind the task runs."""
    return frozenset(name for harness_cls in registry().values() for name in harness_cls.contract.private_home_names)


def registry() -> Mapping[str, type[Harness]]:
    """Every registered harness, loading the entry points on the first call."""
    if not _loaded:
        load_harnesses()
    return _VIEW


def _reset_for_tests() -> None:  # pyright: ignore[reportUnusedFunction] - the test suite is its caller
    """Forget every harness so the next `registry()` loads again. Tests only."""
    global _loaded
    _HARNESSES.clear()
    _loaded = False
