"""The entry-point registry: what it refuses, what each built-in declares, and a third-party kind."""

from __future__ import annotations

import ast
import inspect
import re
import textwrap
import tomllib
from importlib.metadata import entry_points
from importlib.util import find_spec
from pathlib import Path
from types import MappingProxyType
from typing import Any, ClassVar, Literal, NamedTuple

import pytest
from pydantic import AliasChoices, AliasPath, BaseModel, ConfigDict, Field, create_model

from coder_eval.harness.base import AdapterHarness, CliHarness, Harness
from coder_eval.harness.registry import (
    HARNESS_GROUP,
    HarnessRegistryError,
    load_harnesses,
    model_credential_names,
    registry,
    resolved_contract,
    settings_models,
    validate_registration,
)
from coder_eval.resolve.load import load_experiments
from coder_eval.resolve.merge import MergeError, validate_paths
from coder_eval.resolve.overrides import apply_overrides
from coder_eval.schema.inputs.agent_config import (
    ALL_EXTRA,
    BaseAgentConfig,
    install_kind_config,
    kind_configs,
    parse_agent_config,
)
from coder_eval.schema.inputs.credentials import credential_names
from coder_eval.schema.inputs.enums import CANONICAL_TOOL_NAMES, PermissionMode
from coder_eval.schema.inputs.harness_contract import (
    Enforcement,
    HarnessContract,
    TimingBasis,
    ToolNameMap,
    UsageGranularity,
    VersionRange,
)
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.settings import CREDENTIAL, HarnessSettings, Settings, credential_fields, environment_names
from coder_eval.spi import SPI_VERSION
from coder_eval.testing.conformance import conformance_spec
from coder_eval_none.harness import NoneHarness
from tests.unit.harness.conftest import Install, entry_point
from tests.unit.harness.fake_harness import DEMO_KIND, SECOND_KIND, DemoAgentConfig, DemoHarness
from tools.workspace import released_kinds


_DECLARED_NAMES = ("kind", "spi_version", "contract", "config_model", "launch", "decode", "finish")
"""What a class on no base needs to pass every check before the base check."""


BUILT_INS = ["antigravity", "claude-code", "codex", "delegate", "freehand", "grok-build", "none", "opencode", "pi"]
CRITERIA = [{"type": "file_exists", "path": "out.txt", "description": "out exists"}]
REPO = Path(__file__).resolve().parents[3]


def _requirement_name(requirement: str) -> str:
    return re.split(r"[=<>!~;\[ ]", requirement, maxsplit=1)[0]


def _root_project() -> dict[str, Any]:
    return tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]


def _harness_distributions() -> list[str]:
    """The distribution name of each package under `harnesses/`."""
    return sorted(
        path.name.replace("_", "-") for path in (REPO / "harnesses").iterdir() if (path / "pyproject.toml").is_file()
    )


def _kind_distributions() -> dict[str, str]:
    """Each kind an installed entry point registers -> the distribution that holds the entry point."""
    return {
        point.name: point.dist.name.replace("_", "-")
        for point in entry_points(group=HARNESS_GROUP)
        if point.dist is not None
    }


def _all_extra() -> set[str]:
    return {
        _requirement_name(requirement) for requirement in _root_project()["optional-dependencies"].get(ALL_EXTRA, [])
    }


HARNESS_EXTRAS = sorted(
    (extra, name)
    for extra, requirements in _root_project()["optional-dependencies"].items()
    if len(requirements) == 1 and (name := _requirement_name(requirements[0])) in _harness_distributions()
)
"""Each root extra whose one requirement is a `harnesses/` distribution, with that distribution."""


def _assigns_to_self(function: ast.FunctionDef) -> bool:
    receiver = function.args.args[0].arg
    targets = [
        target
        for node in ast.walk(function)
        for target in (
            node.targets
            if isinstance(node, ast.Assign)
            else [node.target]
            if isinstance(node, ast.AugAssign | ast.AnnAssign)
            else []
        )
    ]
    return any(
        isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == receiver
        for target in targets
        for node in ast.walk(target)
    )


class _StaleConfig(DemoAgentConfig):
    """A config class an earlier, partly applied load would have left in the schema map."""


_CONTRACT_FIELDS: dict[str, Any] = {
    "system_prompt": Enforcement.UNSUPPORTED,
    "plugin_skills": Enforcement.UNSUPPORTED,
    "permission_mode": Enforcement.UNSUPPORTED,
    "allowed_tools": Enforcement.UNSUPPORTED,
    "disallowed_tools": Enforcement.UNSUPPORTED,
    "cooperative_stop": True,
    "reports_cost": False,
    "usage_granularity": UsageGranularity.STEP,
    "timing_basis": TimingBasis.TURN_CLOCK,
    "stall_seconds": None,
    "honours_route": False,
}


def _contract(**overrides: Any) -> HarnessContract:
    return HarnessContract(**(_CONTRACT_FIELDS | overrides))


class TestTotality:
    def test_every_kind_has_a_registration(self) -> None:
        assert set(registry()) == set(kind_configs())

    def test_each_registration_carries_its_own_config_class(self) -> None:
        for kind, harness_cls in registry().items():
            assert harness_cls.kind == kind
            assert harness_cls.config_model is kind_configs()[kind]

    def test_the_built_in_kinds_are_the_known_set(self) -> None:
        assert sorted(released_kinds(registry())) == BUILT_INS

    def test_every_package_under_harnesses_actually_registers(self) -> None:
        """A package the workspace holds but nothing installs never registers.

        `[tool.uv.workspace] members = ["harnesses/*"]` makes a directory a member; only a root
        dependency or the kind's extra, plus a `[tool.uv.sources]` entry, installs it. Without
        both, its entry point never loads and `registry()` is quietly short — which the known-set
        pin above cannot see, because it pins what is there rather than what ought to be. A vendor
        kind comes from its own distribution behind an extra, so only the kinds a `harnesses/`
        package registers are counted.
        """
        project = _root_project()
        packaged = _harness_distributions()
        base = {_requirement_name(requirement) for requirement in project["dependencies"]}
        kinds = {distribution: kind for kind, distribution in _kind_distributions().items()}
        extras = project["optional-dependencies"]
        missing = [
            distribution
            for distribution in packaged
            if distribution not in base
            and extras.get(kinds.get(distribution, ""), []) != [f"{distribution}=={project['version']}"]
        ]
        assert not missing, f"{missing} sit under harnesses/ but no root dependency and no kind's extra installs them"
        from_plugins = [kind for kind, distribution in _kind_distributions().items() if distribution in packaged]
        assert len(packaged) == len(from_plugins), f"{len(packaged)} packaged, {len(from_plugins)} registered"

    def test_the_base_install_holds_the_default_kind(self) -> None:
        """A bare install runs the default experiment and no opt-in harness (ADR 0002#harness-extra-named-kind)."""
        base = {
            name
            for requirement in _root_project()["dependencies"]
            if (name := _requirement_name(requirement)).startswith("coder-eval-")
        }
        assert base == {"coder-eval-none", "coder-eval-claude"}
        default_kind = load_experiments(None, environ={})[1].defaults.agent["type"]
        assert _kind_distributions()[default_kind] in base

    def test_all_installs_every_released_harness_outside_the_base(self) -> None:
        distributions = _kind_distributions()
        released = {distributions[kind] for kind in released_kinds(registry())}
        base = {_requirement_name(requirement) for requirement in _root_project()["dependencies"]}
        assert _all_extra() == released - base

    def test_the_refusal_case_covers_every_harness_extra(self) -> None:
        """The case below is the only proof of a base install, so its parameters may not be empty."""
        derived = [distribution for _, distribution in HARNESS_EXTRAS]
        assert derived
        assert set(derived) == _all_extra() - {"coder-eval-uipath"}

    def test_the_base_venv_import_check_names_every_package_of_all(self) -> None:
        """`make verify-noextra` fails a base venv that imports any package of `[all]`; a name left
        out of its loop lets that harness's refusal case skip instead of fail."""
        loop = re.search(r"^\tfor package in ([\w ]+); do", (REPO / "Makefile").read_text(encoding="utf-8"), re.M)
        assert loop is not None
        assert set(loop.group(1).split()) == {name.replace("-", "_") for name in _all_extra()}

    @pytest.mark.parametrize(("kind", "distribution"), HARNESS_EXTRAS, ids=[kind for kind, _ in HARNESS_EXTRAS])
    def test_a_kind_behind_its_extra_is_refused_without_it(self, kind: str, distribution: str) -> None:
        """A base install registers no opt-in kind, and `plan` names its extra (ADR 0002#extra-optional-task-needs)."""
        if find_spec(distribution.replace("-", "_")) is not None:
            pytest.skip(f"the [{kind}] extra is installed; `make verify-noextra` runs this case")
        assert kind not in registry()
        with pytest.raises(ValueError, match=re.escape(f"pip install 'coder-eval[{kind}]' installs it")):
            parse_agent_config(type=kind)

    def test_delegate_is_not_registered_without_the_extra(self) -> None:
        """Without `[uipath]` the kind is not installed, and the core names it nowhere."""
        if find_spec("coder_eval_uipath") is not None:
            pytest.skip("the [uipath] extra is installed; `make verify-noextra` runs this case")
        assert "delegate" not in registry()

    def test_every_kind_declares_a_contract(self) -> None:
        for harness_cls in registry().values():
            assert isinstance(harness_cls.contract, HarnessContract)

    def test_every_kind_declares_its_own_spi_version(self) -> None:
        """A literal on the class itself, never one inherited from the core it is loaded into."""
        undeclared = [kind for kind, harness_cls in registry().items() if "spi_version" not in vars(harness_cls)]
        assert undeclared == []

    def test_a_harness_launch_keeps_no_state_for_drive(self) -> None:
        """`drive` reads only the `Launch` it is given, so `launch` writes no attribute of the instance."""
        stateful: list[str] = []
        for kind, harness_cls in registry().items():
            owner = next(base for base in harness_cls.__mro__ if "launch" in vars(base))
            if owner is Harness:
                continue
            module = ast.parse(textwrap.dedent(inspect.getsource(harness_cls.launch)))
            function = module.body[0]
            assert isinstance(function, ast.FunctionDef)
            if _assigns_to_self(function):
                stateful.append(kind)
        assert stateful == []


class TestRegistrationValidation:
    """Every built-in passes the rules the registry applies to a third-party package."""

    def test_every_built_in_passes_its_own_rule(self) -> None:
        for kind, harness_cls in registry().items():
            validate_registration(kind, harness_cls)

    def test_tool_names_exist_iff_a_tool_list_is_enforced(self) -> None:
        """Either list enforcing is enough, which is the rule the code applies."""
        for harness_cls in registry().values():
            enforces = (
                harness_cls.contract.allowed_tools is Enforcement.ENFORCED
                or harness_cls.contract.disallowed_tools is Enforcement.ENFORCED
            )
            assert (harness_cls.tool_names is not None) == enforces

    def test_enforcing_without_a_tool_map_is_refused(self) -> None:
        class _NoMap(DemoHarness):
            kind: ClassVar[str] = DEMO_KIND
            contract: ClassVar[HarnessContract] = _contract(
                allowed_tools=Enforcement.ENFORCED,
                disallowed_tools=Enforcement.ENFORCED,
                permission_mode=Enforcement.ENFORCED,
                permission_modes=frozenset({PermissionMode.PLAN}),
            )

        with pytest.raises(HarnessRegistryError, match="exactly when its"):
            validate_registration(DEMO_KIND, _NoMap)

    @pytest.mark.parametrize("field", ["reports_cost", "stall_seconds", "honours_route"])
    def test_a_contract_that_leaves_a_guard_field_unset_is_refused(self, field: str) -> None:
        fields = {name: value for name, value in _CONTRACT_FIELDS.items() if name != field}
        undeclared = type("_Undeclared", (DemoHarness,), {"contract": HarnessContract(**fields)})
        with pytest.raises(HarnessRegistryError, match=rf"does not set \['{field}'\]"):
            validate_registration(DEMO_KIND, undeclared)

    def test_a_watchdog_disarmed_on_purpose_is_declared(self) -> None:
        validate_registration(DEMO_KIND, type("_Disarmed", (DemoHarness,), {"contract": _contract(stall_seconds=None)}))

    def test_a_copied_contract_stays_declared(self) -> None:
        copied = DemoHarness.contract.model_copy(update={"stall_seconds": 60})
        assert {"reports_cost", "stall_seconds", "honours_route"} <= copied.model_fields_set
        validate_registration(DEMO_KIND, type("_Copied", (DemoHarness,), {"contract": copied}))

    def test_a_tool_map_without_enforcement_is_refused(self) -> None:
        class _StrayMap(DemoHarness):
            tool_names: ClassVar[ToolNameMap | None] = registry()["pi"].tool_names

        with pytest.raises(HarnessRegistryError, match="exactly when its"):
            validate_registration(DEMO_KIND, _StrayMap)

    def test_a_harness_written_against_spi_3_is_refused(self) -> None:
        """A harness built for another SPI is refused, a higher one included."""
        stale = type("_Stale", (DemoHarness,), {"spi_version": 3})
        with pytest.raises(
            HarnessRegistryError,
            match=rf"written against coder_eval SPI 3, but this coder_eval provides SPI {SPI_VERSION}",
        ):
            validate_registration(DEMO_KIND, stale)

    @pytest.mark.parametrize(
        ("attribute", "value", "message"),
        [
            ("kind", "other", "must name one kind"),
            ("spi_version", SPI_VERSION + 1, "was written against coder_eval SPI"),
            ("spi_version", None, "declares no `spi_version`"),
            ("contract", "not a contract", "must declare `contract"),
            ("config_model", BaseAgentConfig, "must declare"),
        ],
        ids=[
            "kind",
            "spi-version",
            "no-spi-version",
            "contract",
            "config-type",
        ],
    )
    def test_one_broken_declaration_per_case(self, attribute: str, value: object, message: str) -> None:
        broken = type("_Broken", (DemoHarness,), {attribute: value})
        with pytest.raises(HarnessRegistryError, match=message):
            validate_registration(DEMO_KIND, broken)

    def test_a_class_on_no_base_is_refused(self) -> None:
        bare = type("_Bare", (Harness,), {name: getattr(DemoHarness, name) for name in _DECLARED_NAMES})
        with pytest.raises(HarnessRegistryError, match=r"_Bare must build on exactly one of .*got none"):
            validate_registration(DEMO_KIND, bare)

    def test_a_class_on_two_bases_is_refused(self) -> None:
        class _Both(DemoHarness, AdapterHarness[Any]):  # type: ignore[misc]
            pass

        with pytest.raises(
            HarnessRegistryError, match=r"_Both must build on exactly one of .*CliHarness.*AdapterHarness"
        ):
            validate_registration(DEMO_KIND, _Both)

    def test_in_process_tools_off_the_adapter_base_are_refused(self) -> None:
        hosting = type("_Hosting", (DemoHarness,), {"hosts_in_process_tools": True})
        with pytest.raises(HarnessRegistryError, match=r"_Hosting hosts in-process tools but builds on CliHarness"):
            validate_registration(DEMO_KIND, hosting)

    def test_a_config_model_that_is_not_an_agent_config_is_refused(self) -> None:
        class _Alien(BaseModel):
            model_config = ConfigDict(extra="forbid")
            type: Literal["byoa-demo"] = "byoa-demo"

        broken = type("_Broken", (DemoHarness,), {"config_model": _Alien})
        with pytest.raises(HarnessRegistryError, match="must be a BaseAgentConfig subclass"):
            validate_registration(DEMO_KIND, broken)

    def test_a_settings_model_that_is_not_harness_settings_is_refused(self) -> None:
        broken = type("_Broken", (DemoHarness,), {"settings_model": BaseModel})
        with pytest.raises(HarnessRegistryError, match="settings_model must be a HarnessSettings subclass"):
            validate_registration(DEMO_KIND, broken)

    def test_a_credential_the_redactor_would_not_recognise_is_refused(self) -> None:
        class _Secretish(HarnessSettings):
            codex_secretish: str | None = Field(default=None, json_schema_extra=CREDENTIAL)

        broken = type("_Broken", (DemoHarness,), {"settings_model": _Secretish})
        with pytest.raises(HarnessRegistryError, match=r"_Secretish\.codex_secretish is a credential"):
            validate_registration(DEMO_KIND, broken)

    def test_a_credential_with_one_name_off_the_suffix_rule_is_refused(self) -> None:
        """pydantic reads every choice, so one non-credential name would leak past the redactor."""

        class _TwoNames(HarnessSettings):
            demo_key: str | None = Field(
                default=None, json_schema_extra=CREDENTIAL, validation_alias=AliasChoices("demo_key", "demopass")
            )

        broken = type("_Broken", (DemoHarness,), {"settings_model": _TwoNames})
        with pytest.raises(HarnessRegistryError, match=r"\['DEMOPASS'\] do not read as one"):
            validate_registration(DEMO_KIND, broken)

    @pytest.mark.parametrize(
        "spelling",
        [
            {"alias": "SOMEPASS"},
            {"validation_alias": "SOMEPASS"},
            {"validation_alias": AliasPath("SOMEPASS")},
            {"validation_alias": AliasChoices("demo_api_key", AliasPath("SOMEPASS"))},
        ],
        ids=["alias", "bare-validation-alias", "alias-path", "alias-path-choice"],
    )
    def test_a_credential_read_through_any_alias_form_is_refused(self, spelling: dict[str, Any]) -> None:
        """pydantic-settings reads each of these names; a credential off the suffix rule would leak."""
        aliased = create_model(
            "_Aliased",
            __base__=HarnessSettings,
            demo_api_key=(str | None, Field(None, json_schema_extra=CREDENTIAL, **spelling)),
        )
        broken = type("_Broken", (DemoHarness,), {"settings_model": aliased})
        with pytest.raises(HarnessRegistryError, match=r"\['SOMEPASS'\] do not read as one"):
            validate_registration(DEMO_KIND, broken)

    def test_a_declared_credential_variable_off_the_suffix_rule_is_refused(self) -> None:
        """`docker run` would carry it by name: only a credential-shaped name stays off it."""
        contract = DemoHarness.contract.model_copy(update={"credential_variables": ("DEMO_API_KEY", "MY_AUTH")})
        broken = type("_Broken", (DemoHarness,), {"contract": contract})
        with pytest.raises(HarnessRegistryError, match=r"credential_variables \['MY_AUTH'\] that do not read as"):
            validate_registration(DEMO_KIND, broken)

    def test_a_credential_named_by_the_suffix_rule_registers(self) -> None:
        class _Keyed(HarnessSettings):
            demo_api_key: str | None = Field(default=None, json_schema_extra=CREDENTIAL)

        validate_registration(DEMO_KIND, type("_Keyed", (DemoHarness,), {"settings_model": _Keyed}))

    def test_a_config_model_that_allows_extras_is_refused(self) -> None:
        class _Loose(DemoAgentConfig):
            model_config = ConfigDict(extra="allow")

        broken = type("_Broken", (DemoHarness,), {"config_model": _Loose})
        with pytest.raises(HarnessRegistryError, match="extra='forbid'"):
            validate_registration(DEMO_KIND, broken)

    @pytest.mark.parametrize(
        ("legacy", "reason"),
        [({"model": None}, "is a field"), ({"nohint": ...}, "has no removed_keys hint")],
        ids=["a-field", "no-hint"],
    )
    def test_a_0_12_key_that_is_a_field_or_has_no_hint_is_refused(self, legacy: dict[str, Any], reason: str) -> None:
        class _Legacy(DemoAgentConfig):
            legacy_unset_keys = MappingProxyType(legacy)

        broken = type("_Broken", (DemoHarness,), {"config_model": _Legacy})
        (key,) = legacy
        message = rf"harness kind 'byoa-demo': _Broken's config declares the 0\.12 key '{key}', which {reason};"
        with pytest.raises(HarnessRegistryError, match=message):
            validate_registration(DEMO_KIND, broken)


class TestThePermissionDefault:
    """The unset ``permission_mode`` of a config class is one its contract honours."""

    def test_a_default_outside_the_enforced_modes_is_refused(self) -> None:
        class _AcceptsAll(DemoAgentConfig):
            permission_mode: PermissionMode | None = PermissionMode.BYPASS_PERMISSIONS

        broken = type(
            "_Broken",
            (DemoHarness,),
            {
                "config_model": _AcceptsAll,
                "contract": _contract(
                    permission_mode=Enforcement.ENFORCED, permission_modes=frozenset({PermissionMode.PLAN})
                ),
            },
        )
        message = (
            r"harness kind 'byoa-demo': config class _AcceptsAll defaults permission_mode to 'bypassPermissions', "
            + r"but its contract honours \['plan'\]"
        )
        with pytest.raises(HarnessRegistryError, match=message):
            validate_registration(DEMO_KIND, broken)

    def test_an_unsupported_row_with_a_mode_default_is_refused(self) -> None:
        class _KeepsTheBase(BaseAgentConfig):
            type: Literal["byoa-demo"]  # type: ignore[assignment]

        broken = type("_Broken", (DemoHarness,), {"config_model": _KeepsTheBase})
        message = (
            r"harness kind 'byoa-demo': config class _KeepsTheBase defaults permission_mode to 'bypassPermissions', "
            + r"but its contract honours no mode \(None\)"
        )
        with pytest.raises(HarnessRegistryError, match=message):
            validate_registration(DEMO_KIND, broken)

    def test_an_enforced_row_with_no_default_is_refused(self) -> None:
        broken = type(
            "_Broken",
            (DemoHarness,),
            {
                "contract": _contract(
                    permission_mode=Enforcement.ENFORCED, permission_modes=frozenset({PermissionMode.PLAN})
                )
            },
        )
        with pytest.raises(HarnessRegistryError, match="defaults permission_mode to None"):
            validate_registration(DEMO_KIND, broken)

    def test_a_default_inside_the_enforced_modes_is_accepted(self) -> None:
        class _PlanOnly(DemoAgentConfig):
            permission_mode: PermissionMode | None = PermissionMode.PLAN

        accepted = type(
            "_Accepted",
            (DemoHarness,),
            {
                "config_model": _PlanOnly,
                "contract": _contract(
                    permission_mode=Enforcement.ENFORCED, permission_modes=frozenset({PermissionMode.PLAN})
                ),
            },
        )
        validate_registration(DEMO_KIND, accepted)


class TestLoading:
    def test_a_plugin_kind_is_discovered(self, installed: Install) -> None:
        assert DEMO_KIND in installed([entry_point(DEMO_KIND, "DemoHarness")])

    def test_task_yaml_accepts_plugin_kind_and_custom_field(self, installed: Install) -> None:
        installed([entry_point(DEMO_KIND, "DemoHarness")])
        task = TaskDefinition(
            task_id="t1",
            description="d",
            initial_prompt="hi",
            agent={"type": DEMO_KIND, "demo_label": "custom", "model": "m"},
            success_criteria=CRITERIA,
        )
        assert type(task.agent) is DemoAgentConfig
        assert task.agent.demo_label == "custom"

    def test_cli_override_validates_against_plugin_config(self, installed: Install) -> None:
        installed([entry_point(DEMO_KIND, "DemoHarness")])
        validate_paths(["agent.demo_label", "agent.model"])
        task = TaskDefinition(
            task_id="t1",
            description="d",
            initial_prompt="hi",
            agent={"type": DEMO_KIND},
            success_criteria=CRITERIA,
        )
        apply_overrides(task, {"agent.demo_label": "overridden"})
        assert task.agent is not None
        assert task.agent.demo_label == "overridden"

    def test_an_unknown_override_path_still_suggests_the_plugin_field(self, installed: Install) -> None:
        installed([entry_point(DEMO_KIND, "DemoHarness")])
        with pytest.raises(MergeError) as caught:
            validate_paths(["agent.demo_labl"])
        assert caught.value.suggestion == "demo_label"

    def test_two_entry_points_for_one_kind_are_refused(self, installed: Install) -> None:
        points = [entry_point(DEMO_KIND, "DemoHarness"), entry_point(DEMO_KIND, "OtherHarness")]
        with pytest.raises(HarnessRegistryError, match="claimed by two entry points") as caught:
            installed(points)
        assert all(point.value in str(caught.value) for point in points)
        assert DEMO_KIND not in registry()

    def test_a_refusal_after_a_good_entry_point_installs_nothing(self, installed: Install) -> None:
        """The install phase is all or nothing, so a partial group cannot leave half a kind behind."""
        install_kind_config(DEMO_KIND, _StaleConfig)
        points = [entry_point(SECOND_KIND, "SecondHarness"), entry_point(DEMO_KIND, "DemoHarness")]
        with pytest.raises(HarnessRegistryError, match="cannot shadow it"):
            installed(points)
        assert SECOND_KIND not in registry()
        assert SECOND_KIND not in kind_configs()

    def test_a_second_class_for_a_registered_kind_is_refused(self, installed: Install) -> None:
        installed([entry_point(DEMO_KIND, "DemoHarness")])
        with pytest.raises(HarnessRegistryError, match="cannot shadow it"):
            load_harnesses(entry_points=lambda group: [entry_point(DEMO_KIND, "OtherHarness")] if group else [])

    def test_an_entry_point_that_is_not_a_harness_subclass_is_refused(self, installed: Install) -> None:
        with pytest.raises(HarnessRegistryError, match="is not a Harness subclass"):
            installed([entry_point(DEMO_KIND, "DemoAgentConfig")])
        assert DEMO_KIND not in registry()

    def test_an_import_failure_names_the_entry_point(self, installed: Install) -> None:
        point = entry_point(DEMO_KIND, "DemoHarness", module="tests.unit.harness.nonesuch")
        with pytest.raises(HarnessRegistryError, match="could not be loaded") as caught:
            installed([point])
        assert isinstance(caught.value.__cause__, ModuleNotFoundError)

    def test_loading_the_same_classes_again_is_a_no_op(self, installed: Install) -> None:
        """A second load leaves the same class objects in both maps, and installs nothing beside them.

        Tolerating the call is not the claim: what makes the no-op safe is that identity decides,
        which the case above shows from the other side by refusing a different class.
        """
        first = dict(installed([entry_point(DEMO_KIND, "DemoHarness")]))
        second = dict(installed([entry_point(DEMO_KIND, "DemoHarness")]))
        assert list(second) == list(first) == [DEMO_KIND]
        assert second[DEMO_KIND] is first[DEMO_KIND] is DemoHarness
        assert kind_configs()[DEMO_KIND] is DemoAgentConfig
        assert list(kind_configs()) == [DEMO_KIND]

    def test_an_unknown_kind_lists_the_registered_kinds(self, installed: Install) -> None:
        installed([entry_point(DEMO_KIND, "DemoHarness")])
        with pytest.raises(ValueError, match="unknown agent type 'bogus'") as caught:
            parse_agent_config(type="bogus")
        assert DEMO_KIND in str(caught.value)

    @pytest.mark.parametrize(
        ("agent_type", "expected", "absent"),
        [
            ("codex", "pip install 'coder-eval[codex]' installs it", "the extras are"),
            ("pi", "pip install 'coder-eval[pi]' installs it", "the extras are"),
            ("uipath", "pip install 'coder-eval[uipath]' installs it", "the extras are"),
            (
                "bogus",
                "the extras are all, antigravity, codex, freehand, grok-build, harbor, litellm, opencode, pi, uipath;",
                "coder-eval[bogus]",
            ),
            ("dev", "the extras are", "coder-eval[dev]"),
            ("delegate", "pip install 'coder-eval[all]' installs every built-in harness", "coder-eval[delegate]"),
            ("all", "the extras are", "coder-eval[all]' installs it"),
            (7, "installed kinds are", "pip install"),
        ],
        ids=["codex", "pi", "uipath", "bogus", "dev", "delegate", "all", "int"],
    )
    def test_an_uninstalled_kind_gets_the_install_hint(
        self, installed: Install, agent_type: object, expected: str, absent: str
    ) -> None:
        installed([entry_point(DEMO_KIND, "DemoHarness")])
        with pytest.raises(ValueError, match="unknown agent type") as caught:
            parse_agent_config(type=agent_type)
        message = str(caught.value)
        assert expected in message
        assert absent not in message
        if isinstance(agent_type, str):
            assert message.split(";")[0] == f"unknown agent type {agent_type!r}"

    def test_the_registry_is_read_only(self) -> None:
        with pytest.raises(TypeError):
            registry()["forged"] = registry()["pi"]  # type: ignore[index]


class Vocabulary(NamedTuple):
    """One harness's native tool names, the canonical names it has no tool for, and those it cannot grant."""

    forward: dict[str, str]
    no_equivalent: frozenset[str]
    ungranted: frozenset[str] = frozenset()

    def as_map(self) -> ToolNameMap:
        return ToolNameMap.from_inverse(self.forward, no_equivalent=self.no_equivalent, ungranted=self.ungranted)


class Declared(NamedTuple):
    """What moved verbatim into one kind's own package."""

    contract: HarnessContract
    base: type[Harness]
    executable: str | None
    tool_names: ToolNameMap | None


DECLARED: dict[str, Declared] = {
    "claude-code": Declared(
        contract=HarnessContract(
            system_prompt=Enforcement.ENFORCED,
            system_prompt_semantics="append",
            plugin_skills=Enforcement.ENFORCED,
            permission_mode=Enforcement.ENFORCED,
            allowed_tools=Enforcement.ENFORCED,
            disallowed_tools=Enforcement.ENFORCED,
            cooperative_stop=True,
            reports_cost=True,
            honours_route=True,
            usage_granularity=UsageGranularity.GENERATION,
            timing_basis=TimingBasis.TURN_CLOCK,
            reports_first_output_latency=True,
            permission_modes=frozenset(PermissionMode),
            stall_seconds=120,
            version_range=VersionRange(minimum="2.0.0"),
            home_files=(".claude/settings.json",),
            login_files=(".claude/.credentials.json",),
            home_dirs=(".claude.json", ".claude.json.backup"),
            session_resume=True,
            credential_variables=("ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"),
        ),
        base=AdapterHarness,
        executable="claude",
        tool_names=ToolNameMap(names={name: (name,) for name in CANONICAL_TOOL_NAMES}, mcp_names=True),
    ),
    "codex": Declared(
        contract=HarnessContract(
            system_prompt=Enforcement.ENFORCED,
            system_prompt_semantics="append",
            plugin_skills=Enforcement.ENFORCED,
            permission_mode=Enforcement.UNSUPPORTED,
            allowed_tools=Enforcement.UNSUPPORTED,
            disallowed_tools=Enforcement.UNSUPPORTED,
            cooperative_stop=True,
            reports_cost=False,
            usage_granularity=UsageGranularity.GENERATION,
            timing_basis=TimingBasis.CLI_EPOCH_MS,
            reports_first_output_latency=True,
            sdk_package="openai-codex",
            stall_seconds=120,
            version_range=VersionRange(minimum="0.156.1", below="0.157.0"),
            empty_turn_exempt=False,
            home_dirs=(".codex",),
            session_resume=True,
        ),
        base=AdapterHarness,
        executable="codex",
        tool_names=None,
    ),
    "antigravity": Declared(
        contract=HarnessContract(
            system_prompt=Enforcement.ENFORCED,
            system_prompt_semantics="append",
            plugin_skills=Enforcement.ENFORCED,
            permission_mode=Enforcement.ENFORCED,
            allowed_tools=Enforcement.ENFORCED,
            disallowed_tools=Enforcement.ENFORCED,
            cooperative_stop=True,
            usage_granularity=UsageGranularity.GENERATION,
            timing_basis=TimingBasis.TURN_CLOCK,
            permission_modes=frozenset({PermissionMode.PLAN, PermissionMode.BYPASS_PERMISSIONS}),
            sdk_package="google-antigravity",
            stall_seconds=120,
            empty_turn_exempt=False,
            home_dirs=(".antigravity/sessions", ".gemini/antigravity"),
            session_resume=True,
        ),
        base=AdapterHarness,
        executable=None,
        tool_names=Vocabulary(
            {
                "run_command": "Bash",
                "create_file": "Write",
                "edit_file": "Edit",
                "view_file": "Read",
                "search_directory": "Grep",
                "find_file": "Glob",
                "list_directory": "LS",
                "invoke_subagent": "Agent",
                "run_workflow": "Agent",
                "search_web": "WebSearch",
                "read_url_content": "WebFetch",
                "generate_image": "GenerateImage",
                "ask_question": "AskUserQuestion",
                "finish": "Finish",
            },
            frozenset(
                {"NotebookEdit", "Skill", "TaskCreate", "TaskGet", "TaskList", "TaskUpdate", "TodoWrite", "ToolSearch"}
            ),
            frozenset({"Agent"}),
        ).as_map(),
    ),
    "opencode": Declared(
        contract=HarnessContract(
            system_prompt=Enforcement.ENFORCED,
            system_prompt_semantics="append",
            plugin_skills=Enforcement.ENFORCED,
            permission_mode=Enforcement.ENFORCED,
            allowed_tools=Enforcement.ENFORCED,
            disallowed_tools=Enforcement.ENFORCED,
            cooperative_stop=True,
            usage_granularity=UsageGranularity.STEP,
            timing_basis=TimingBasis.CLI_EPOCH_MS,
            permission_modes=frozenset({PermissionMode.PLAN, PermissionMode.BYPASS_PERMISSIONS}),
            stall_seconds=120,
            version_range=VersionRange(minimum="1.18.0"),
            home_dirs=(".coder_eval/opencode/system_prompt.md",),
            session_resume=True,
            credential_variables=("OPENROUTER_API_KEY",),
        ),
        base=CliHarness,
        executable="opencode",
        tool_names=Vocabulary(
            {
                "bash": "Bash",
                "read": "Read",
                "write": "Write",
                "edit": "Edit",
                "patch": "Edit",
                "multiedit": "Edit",
                "glob": "Glob",
                "grep": "Grep",
                "list": "LS",
                "webfetch": "WebFetch",
                "websearch": "WebSearch",
                "todowrite": "TodoWrite",
                "todoread": "TodoRead",
                "task": "Agent",
                "apply_patch": "Write",
                "skill": "Skill",
            },
            frozenset(
                {"AskUserQuestion", "NotebookEdit", "TaskCreate", "TaskGet", "TaskList", "TaskUpdate", "ToolSearch"}
            ),
        ).as_map(),
    ),
    "pi": Declared(
        contract=HarnessContract(
            system_prompt=Enforcement.ENFORCED,
            system_prompt_semantics="append",
            plugin_skills=Enforcement.ENFORCED,
            permission_mode=Enforcement.ENFORCED,
            allowed_tools=Enforcement.ENFORCED,
            disallowed_tools=Enforcement.ENFORCED,
            cooperative_stop=True,
            usage_granularity=UsageGranularity.STEP,
            timing_basis=TimingBasis.TURN_CLOCK,
            reports_first_output_latency=True,
            permission_modes=frozenset({PermissionMode.PLAN, PermissionMode.BYPASS_PERMISSIONS}),
            stall_seconds=120,
            version_range=VersionRange(minimum="0.85.0"),
            home_dirs=(".pi/coder-eval-sessions",),
            session_resume=True,
            credential_variables=("OPENROUTER_API_KEY",),
        ),
        base=CliHarness,
        executable="pi",
        tool_names=Vocabulary(
            {
                "bash": "Bash",
                "read": "Read",
                "write": "Write",
                "edit": "Edit",
                "patch": "Edit",
                "multiedit": "Edit",
                "find": "Glob",
                "grep": "Grep",
                "list": "LS",
                "ls": "LS",
                "webfetch": "WebFetch",
                "todowrite": "TodoWrite",
                "todoread": "TodoRead",
                "task": "Agent",
            },
            frozenset(
                {
                    "AskUserQuestion",
                    "NotebookEdit",
                    "Skill",
                    "TaskCreate",
                    "TaskGet",
                    "TaskList",
                    "TaskUpdate",
                    "ToolSearch",
                    "WebSearch",
                }
            ),
        ).as_map(),
    ),
    "grok-build": Declared(
        contract=HarnessContract(
            system_prompt=Enforcement.ENFORCED,
            system_prompt_semantics="append",
            plugin_skills=Enforcement.ENFORCED,
            permission_mode=Enforcement.ENFORCED,
            allowed_tools=Enforcement.ENFORCED,
            disallowed_tools=Enforcement.ENFORCED,
            cooperative_stop=True,
            honours_route=True,
            usage_granularity=UsageGranularity.GENERATION,
            timing_basis=TimingBasis.TURN_CLOCK,
            permission_modes=frozenset({PermissionMode.PLAN, PermissionMode.BYPASS_PERMISSIONS}),
            stall_seconds=120,
            version_range=VersionRange(minimum="1.0.112"),
            hidden_model_calls=True,
            home_dirs=(".coder_eval/grok",),
            session_resume=True,
            credential_variables=("GROK_API_KEY",),
        ),
        base=CliHarness,
        executable="grok",
        tool_names=Vocabulary(
            {
                "run_terminal_command": "Bash",
                "monitor": "Bash",
                "read_file": "Read",
                "write": "Write",
                "search_replace": "Edit",
                "grep": "Grep",
                "list_dir": "LS",
                "todo_write": "TodoWrite",
                "spawn_subagent": "Agent",
                "workflow": "Agent",
                "ask_user_question": "AskUserQuestion",
            },
            frozenset(
                {
                    "Glob",
                    "NotebookEdit",
                    "Skill",
                    "TaskCreate",
                    "TaskGet",
                    "TaskList",
                    "TaskUpdate",
                    "ToolSearch",
                    "WebFetch",
                    "WebSearch",
                }
            ),
        ).as_map(),
    ),
    "delegate": Declared(
        contract=HarnessContract(
            system_prompt=Enforcement.UNSUPPORTED,
            plugin_skills=Enforcement.ENFORCED,
            permission_mode=Enforcement.UNSUPPORTED,
            allowed_tools=Enforcement.UNSUPPORTED,
            disallowed_tools=Enforcement.UNSUPPORTED,
            cooperative_stop=True,
            usage_granularity=UsageGranularity.GENERATION,
            timing_basis=TimingBasis.TURN_CLOCK,
            stall_seconds=120,
            version_range=VersionRange(minimum="1.202.0", below="1.203.0"),
            home_dirs=(".coder_eval/delegate/host.mjs",),
            session_resume=True,
        ),
        base=CliHarness,
        executable="node",
        tool_names=None,
    ),
    "freehand": Declared(
        contract=HarnessContract(
            system_prompt=Enforcement.UNSUPPORTED,
            plugin_skills=Enforcement.ENFORCED,
            permission_mode=Enforcement.UNSUPPORTED,
            allowed_tools=Enforcement.UNSUPPORTED,
            disallowed_tools=Enforcement.UNSUPPORTED,
            cooperative_stop=True,
            reports_cost=False,
            honours_route=True,
            usage_granularity=UsageGranularity.GENERATION,
            timing_basis=TimingBasis.TURN_CLOCK,
            stall_seconds=300,
            version_range=VersionRange(minimum="0.1.5"),
            empty_turn_exempt=False,
            home_dirs=(".coder_eval/freehand",),
            session_resume=True,
            credential_variables=("ANTHROPIC_API_KEY", "OPENAI_API_KEY"),
        ),
        base=CliHarness,
        executable="freehand",
        tool_names=None,
    ),
    "none": Declared(
        contract=HarnessContract(
            system_prompt=Enforcement.UNSUPPORTED,
            plugin_skills=Enforcement.UNSUPPORTED,
            permission_mode=Enforcement.UNSUPPORTED,
            allowed_tools=Enforcement.UNSUPPORTED,
            disallowed_tools=Enforcement.UNSUPPORTED,
            cooperative_stop=False,
            reports_cost=True,
            usage_granularity=UsageGranularity.TURN,
            timing_basis=TimingBasis.TURN_CLOCK,
            empty_turn_exempt=True,
        ),
        base=CliHarness,
        executable=None,
        tool_names=None,
    ),
}
"""Kind -> the contract, base, executable and tool map this plan named as verbatim moves.

Every field of `HarnessContract` is compared, defaults included, so a kind that gains a
`stall_seconds` or a `version_range` must land in this table in the same phase."""


class TestWhatEachKindDeclares:
    """Every contract field, base, executable and tool map of every built-in kind, field by field.

    A value that moved into its plugin wrongly — a swapped `timing_basis`, a `permission_modes`
    set that lost a member — passes every resolution test. :data:`DECLARED` is the sensor.
    """

    def test_the_table_covers_every_registered_kind(self) -> None:
        """A kind the table forgot would be judged by nothing at all."""
        assert sorted(DECLARED) == sorted(released_kinds(registry())) == BUILT_INS

    @pytest.mark.parametrize("kind", BUILT_INS)
    def test_the_contract_is_the_one_this_plan_moved(self, kind: str) -> None:
        assert registry()[kind].contract == DECLARED[kind].contract

    @pytest.mark.parametrize("kind", BUILT_INS)
    def test_only_grok_build_makes_model_calls_its_stream_does_not_show(self, kind: str) -> None:
        """grok's session-title requests are not in its stream, so its card price is a floor."""
        assert registry()[kind].contract.hidden_model_calls is (kind == "grok-build")

    @pytest.mark.parametrize("kind", BUILT_INS)
    def test_the_base_and_the_host_executable(self, kind: str) -> None:
        """arch#six-built-ins-two: how the runner drives each kind, and which CLI `probe` asks for a version."""
        assert issubclass(registry()[kind], DECLARED[kind].base)
        assert registry()[kind].executable == DECLARED[kind].executable

    @pytest.mark.parametrize("kind", BUILT_INS)
    def test_the_tool_map(self, kind: str) -> None:
        assert registry()[kind].tool_names == DECLARED[kind].tool_names

    @pytest.mark.parametrize("kind", BUILT_INS)
    def test_the_route_flag_matches_the_launch(self, kind: str) -> None:
        """A harness that reads ``spec.route`` or ``spec.cost_tag`` declares ``honours_route``, and only it.

        A text scan: it relies on the ``spec`` parameter name every shipped launch uses.
        """
        package = Path(inspect.getfile(registry()[kind])).parent
        reads = re.compile(r"\bspec\.(route|cost_tag)\b")
        reads_route = any(reads.search(module.read_text(encoding="utf-8")) for module in package.rglob("*.py"))
        assert registry()[kind].contract.honours_route is reads_route

    def test_the_model_credentials_are_the_settings_and_every_harness_credential(self) -> None:
        """The names no container config holds and only a launch carries (ADR 0009#sandbox-docker-env-passthrough)."""
        declared = {name for entry in DECLARED.values() for name in entry.contract.credential_variables}
        names = model_credential_names()
        assert names >= declared | credential_names()
        released = released_kinds(registry())
        by_kind = {
            kind: {
                env_name
                for field_name in credential_fields(model)
                for env_name in environment_names(field_name, model.model_fields[field_name])
            }
            for kind, model in settings_models().items()
        }
        in_released = {name for kind, kind_names in by_kind.items() if kind in released for name in kind_names}
        unreleased = {name for kind, kind_names in by_kind.items() if kind not in released for name in kind_names}
        unreleased -= in_released
        assert names - declared - credential_names() - unreleased == {
            "CODEX_API_KEY",
            "DELEGATE_AUTH_TOKEN",
            "GEMINI_API_KEY",
        }
        assert declared >= {
            "ANTHROPIC_AUTH_TOKEN",
            "CLAUDE_CODE_OAUTH_TOKEN",
            "ANTHROPIC_API_KEY",
            "OPENROUTER_API_KEY",
        }

    def test_only_the_turn_granular_kinds_do_not_count_model_turns(self) -> None:
        """A derived property, so the table cannot state it: it follows from two fields. ``none`` runs no
        model."""
        not_counting = {kind for kind, cls in released_kinds(registry()).items() if not cls.contract.counts_model_turns}
        assert not_counting == {"none"}


class TestToolMapDerivation:
    """Each mapped harness's map is the inverse of its native vocabulary, built once in the table.

    ``from_inverse`` builds every map, so a hand-edited row that
    disagrees with the declared forward map fails ``test_the_tool_map`` rather than at a run.
    What is left here is what inversion alone decides: an alias shares its target's natives.
    """

    def test_a_native_alias_shares_its_targets_natives(self) -> None:
        """``patch`` and ``multiedit`` both mean ``Edit``, so the canonical name lists all three."""
        pi = registry()["pi"].tool_names
        assert pi is not None
        assert pi.names["Edit"] == ("edit", "multiedit", "patch")

    def test_task_shares_agents_natives(self) -> None:
        """``Task`` is an older spelling of ``Agent``; the alias resolves to the same natives."""
        pi = registry()["pi"].tool_names
        assert pi is not None
        assert pi.names["Task"] == pi.names["Agent"] == ("task",)

    def test_a_canonical_name_the_harness_has_no_tool_for_is_an_empty_tuple(self) -> None:
        """An unmapped canonical name means the harness has no such tool, never a dropped name."""
        pi = registry()["pi"].tool_names
        assert pi is not None
        assert pi.names["NotebookEdit"] == ()


@pytest.mark.parametrize("kind", BUILT_INS)
def test_every_kind_is_built(kind: str) -> None:
    """No registered class is a stub: each one builds a launch for its own resolved config."""
    spec = conformance_spec(parse_agent_config(type=kind), workspace_cwd="/workspace", home="/home/agent", prompt="go")
    try:
        registry()[kind]().launch(spec)
    except NotImplementedError as stub:
        pytest.fail(f"the {kind!r} harness is still a stub: {stub}")


def test_a_harness_names_no_vendor_dir_by_default() -> None:
    assert NoneHarness.vendor_dir({}) is None


_TWO_KEYS = ("DEMO_FIRST_KEY", "DEMO_SECOND_TOKEN")
_HOME = (".demo/config.json", ".demo/state.json")
_LOGIN = (".demo/login.json",)


class _HomedDemo(DemoHarness):
    """A demo kind whose class constant names two credentials, two copied HOME files and one login file."""

    contract: ClassVar[HarnessContract] = DemoHarness.contract.model_copy(
        update={"credential_variables": _TWO_KEYS, "home_files": _HOME, "login_files": _LOGIN, "sdk_package": "demo"}
    )


def _resolving(resolved: object, base: type[DemoHarness] = _HomedDemo) -> type[DemoHarness]:
    """A subclass of ``base`` whose `contract_for` returns ``resolved`` for every config."""

    def contract_for(
        cls: type[Harness], config: BaseAgentConfig, settings: Settings, harness_settings: object
    ) -> object:
        del cls, config, settings, harness_settings
        return resolved

    return type("_Resolving", (base,), {"contract_for": classmethod(contract_for)})


def _resolve(harness_cls: type[Harness]) -> HarnessContract:
    return resolved_contract(harness_cls, harness_cls.config_model.model_construct(), Settings(), None)


class TestTheResolvedContract:
    """`resolved_contract` runs the registration checks on what `contract_for` gives, and keeps it within the class."""

    @pytest.mark.parametrize("kind", sorted(registry()))
    def test_the_default_resolves_every_registered_kind_to_its_class_constant(self, kind: str) -> None:
        harness_cls = registry()[kind]
        assert _resolve(harness_cls) == harness_cls.contract

    @pytest.mark.parametrize(
        ("provider", "order"),
        [("anthropic", ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")), ("openai", ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"))],
    )
    def test_freehand_resolves_the_key_of_its_provider_first(self, provider: str, order: tuple[str, ...]) -> None:
        """ADR 0025#freehand-key-by-provider: the order passes the registration checks."""
        harness_cls = registry()["freehand"]
        config = parse_agent_config(type="freehand", provider=provider)
        assert resolved_contract(harness_cls, config, Settings(), None).credential_variables == order

    def test_a_reordered_credential_tuple_and_a_narrowed_home_pass(self) -> None:
        narrowed = _HomedDemo.contract.model_copy(
            update={"credential_variables": tuple(reversed(_TWO_KEYS)), "home_files": _HOME[:1], "login_files": ()}
        )
        assert _resolve(_resolving(narrowed)) == narrowed

    @pytest.mark.parametrize(
        ("update", "allowance"),
        [
            pytest.param({"credential_variables": (*_TWO_KEYS, "DEMO_EXTRA_KEY")}, "may reorder", id="added-name"),
            pytest.param({"credential_variables": _TWO_KEYS[:1]}, "may reorder", id="dropped-name"),
            pytest.param({"credential_variables": (*_TWO_KEYS, _TWO_KEYS[0])}, "may reorder", id="repeated-name"),
            pytest.param({"home_files": (*_HOME, ".ssh/id_rsa")}, "may drop entries", id="added-home-file"),
            pytest.param({"login_files": (*_LOGIN, ".demo/other.json")}, "may drop entries", id="added-login-file"),
            pytest.param({"sdk_package": "other-sdk"}, "must keep", id="other-sdk"),
        ],
    )
    def test_a_resolved_contract_that_widens_the_class_is_refused(self, update: dict[str, Any], allowance: str) -> None:
        widened = _HomedDemo.contract.model_copy(update=update)
        with pytest.raises(
            HarnessRegistryError, match=rf"harness kind 'byoa-demo': _Resolving\.contract_for .*{allowance}"
        ):
            _resolve(_resolving(widened))

    @pytest.mark.parametrize(
        ("resolved", "message"),
        [
            pytest.param(
                HarnessContract(**{k: v for k, v in _CONTRACT_FIELDS.items() if k != "reports_cost"}),
                "does not set",
                id="unset-guard",
            ),
            pytest.param(
                DemoHarness.contract.model_copy(update={"credential_variables": ("MY_AUTH",)}),
                "do not read as",
                id="off-suffix-rule",
            ),
            pytest.param(
                DemoHarness.contract.model_copy(update={"allowed_tools": Enforcement.ENFORCED}),
                "exactly when its",
                id="no-tool-map",
            ),
            pytest.param(
                DemoHarness.contract.model_copy(
                    update={
                        "permission_mode": Enforcement.ENFORCED,
                        "permission_modes": frozenset({PermissionMode.PLAN}),
                    }
                ),
                "defaults permission_mode",
                id="permission-default",
            ),
        ],
    )
    def test_a_resolved_contract_runs_the_registration_checks(self, resolved: HarnessContract, message: str) -> None:
        with pytest.raises(HarnessRegistryError, match=message):
            _resolve(_resolving(resolved, base=DemoHarness))

    def test_a_resolved_contract_that_does_not_validate_is_refused(self) -> None:
        invalid = DemoHarness.contract.model_copy(
            update={"system_prompt": Enforcement.ENFORCED, "system_prompt_semantics": None}
        )
        with pytest.raises(HarnessRegistryError, match="does not validate"):
            _resolve(_resolving(invalid, base=DemoHarness))

    def test_a_value_that_is_not_a_contract_is_refused(self) -> None:
        with pytest.raises(HarnessRegistryError, match="make `contract_for` return a `HarnessContract`"):
            _resolve(_resolving({}))
