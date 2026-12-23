"""``HarnessContract`` and ``ToolNameMap``: the model-level validators and the inversion helper.

The registration checks live with the harness registry and the resolution check with `resolve`;
this module tests the models only.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from coder_eval.schema.inputs.enums import CANONICAL_TOOL_NAMES, PermissionMode
from coder_eval.schema.inputs.harness_contract import (
    Enforcement,
    HarnessContract,
    TimingBasis,
    ToolNameMap,
    UsageGranularity,
    VersionRange,
)


def stub_contract(**fields: Any) -> HarnessContract:
    """A contract with every field enforced, for a test to override one field at a time."""
    base: dict[str, Any] = {
        "system_prompt": Enforcement.ENFORCED,
        "system_prompt_semantics": "append",
        "plugin_skills": Enforcement.ENFORCED,
        "permission_mode": Enforcement.ENFORCED,
        "permission_modes": frozenset({PermissionMode.PLAN}),
        "allowed_tools": Enforcement.ENFORCED,
        "disallowed_tools": Enforcement.ENFORCED,
        "cooperative_stop": True,
        "usage_granularity": UsageGranularity.GENERATION,
        "timing_basis": TimingBasis.TURN_CLOCK,
    }
    return HarnessContract(**{**base, **fields})


def _replace(**fields: Any) -> HarnessContract:
    return HarnessContract(**{**stub_contract().model_dump(), **fields})


def test_an_enforced_prompt_requires_semantics() -> None:
    with pytest.raises(ValidationError, match="system_prompt_semantics"):
        _replace(system_prompt_semantics=None)


def test_an_unsupported_prompt_rejects_semantics() -> None:
    with pytest.raises(ValidationError, match="system_prompt_semantics"):
        _replace(system_prompt=Enforcement.UNSUPPORTED)


def test_an_unsupported_prompt_without_semantics_is_valid() -> None:
    contract = _replace(system_prompt="unsupported", system_prompt_semantics=None)
    assert contract.system_prompt is Enforcement.UNSUPPORTED


def test_a_contract_is_frozen() -> None:
    with pytest.raises(ValidationError):
        stub_contract().cooperative_stop = False  # type: ignore[misc]


@pytest.mark.parametrize("field", ["usage_granularity", "timing_basis"])
def test_a_required_field_is_required(field: str) -> None:
    fields = stub_contract().model_dump()
    del fields[field]
    with pytest.raises(ValidationError, match=field):
        HarnessContract(**fields)


def test_an_unknown_timing_basis_is_rejected() -> None:
    with pytest.raises(ValidationError, match="timing_basis"):
        _replace(timing_basis="wall")


def test_an_unknown_field_is_rejected() -> None:
    with pytest.raises(ValidationError, match="clock_basis"):
        _replace(clock_basis="wall")


def test_an_enforced_permission_mode_requires_a_value_set() -> None:
    with pytest.raises(ValidationError, match="permission_modes"):
        _replace(permission_mode="enforced", permission_modes=None)


def test_an_unsupported_permission_mode_rejects_a_value_set() -> None:
    with pytest.raises(ValidationError, match="permission_modes"):
        _replace(permission_mode="unsupported")


def test_an_empty_value_set_is_rejected() -> None:
    with pytest.raises(ValidationError, match="permission_modes"):
        _replace(permission_mode="enforced", permission_modes=set())


def test_the_value_set_dumps_sorted() -> None:
    contract = _replace(
        permission_mode="enforced",
        permission_modes={PermissionMode.PLAN, PermissionMode.BYPASS_PERMISSIONS},
    )
    assert contract.model_dump(mode="json")["permission_modes"] == ["bypassPermissions", "plan"]


@pytest.mark.parametrize(
    ("granularity", "cooperative", "expected"),
    [
        (UsageGranularity.GENERATION, True, True),
        (UsageGranularity.STEP, True, True),
        (UsageGranularity.TURN, True, False),
        (UsageGranularity.GENERATION, False, False),
    ],
)
def test_counts_model_turns(granularity: UsageGranularity, cooperative: bool, expected: bool) -> None:
    contract = _replace(usage_granularity=granularity, cooperative_stop=cooperative)
    assert contract.counts_model_turns is expected


def test_reports_cost_defaults_to_false() -> None:
    assert stub_contract().reports_cost is False


def _identity_names() -> dict[str, tuple[str, ...]]:
    return {name: (name,) for name in CANONICAL_TOOL_NAMES}


def test_a_missing_canonical_name_is_rejected() -> None:
    names = _identity_names()
    del names["Bash"]
    with pytest.raises(ValidationError, match=r"missing=\['Bash'\]"):
        ToolNameMap(names=names)


def test_an_extra_name_is_rejected() -> None:
    with pytest.raises(ValidationError, match=r"extra=\['LS'\]"):
        ToolNameMap(names={**_identity_names(), "LS": ("ls",)})


def test_from_inverse_rejects_a_name_both_mapped_and_absent() -> None:
    forward = {name.lower(): name for name in CANONICAL_TOOL_NAMES}
    with pytest.raises(ValueError, match=r"in both: \['Bash'\]"):
        ToolNameMap.from_inverse(forward, no_equivalent=frozenset({"Bash"}))


def test_from_inverse_rejects_a_gap() -> None:
    forward = {name.lower(): name for name in CANONICAL_TOOL_NAMES - {"Skill"}}
    with pytest.raises(ValueError, match=r"in neither: \['Skill'\]"):
        ToolNameMap.from_inverse(forward, no_equivalent=frozenset())


def test_from_inverse_drops_telemetry_only_names_and_groups_natives() -> None:
    forward = {name.lower(): name for name in CANONICAL_TOOL_NAMES - {"Edit"}}
    forward |= {"patch": "Edit", "edit": "Edit", "ls": "LS"}
    tool_names = ToolNameMap.from_inverse(forward, no_equivalent=frozenset())
    assert tool_names.names["Edit"] == ("edit", "patch")
    assert "LS" not in tool_names.names


def test_no_equivalent_maps_to_an_empty_tuple() -> None:
    forward = {name.lower(): name for name in CANONICAL_TOOL_NAMES - {"Skill"}}
    assert ToolNameMap.from_inverse(forward, no_equivalent=frozenset({"Skill"})).names["Skill"] == ()


def test_an_alias_shares_its_targets_natives() -> None:
    forward = {name.lower(): name for name in CANONICAL_TOOL_NAMES - {"Task"}}
    assert ToolNameMap.from_inverse(forward, no_equivalent=frozenset()).names["Task"] == ("agent",)


def test_mcp_names_default_off_and_carry_through_from_inverse() -> None:
    forward = {name.lower(): name for name in CANONICAL_TOOL_NAMES}
    assert ToolNameMap(names=_identity_names()).mcp_names is False
    assert ToolNameMap.from_inverse(forward, no_equivalent=frozenset(), mcp_names=True).mcp_names is True


def test_ungranted_defaults_to_empty() -> None:
    assert ToolNameMap(names=_identity_names()).ungranted == frozenset()


def test_from_inverse_passes_ungranted_with_its_aliases() -> None:
    forward = {name.lower(): name for name in CANONICAL_TOOL_NAMES - {"Task"}}
    tool_names = ToolNameMap.from_inverse(forward, no_equivalent=frozenset(), ungranted=frozenset({"Agent"}))
    assert tool_names.ungranted == frozenset({"Agent", "Task"})


def test_an_ungranted_name_with_no_native_tool_is_rejected() -> None:
    forward = {name.lower(): name for name in CANONICAL_TOOL_NAMES - {"Skill"}}
    with pytest.raises(ValidationError, match=r"ungranted .*\['Skill'\]"):
        ToolNameMap.from_inverse(forward, no_equivalent=frozenset({"Skill"}), ungranted=frozenset({"Skill"}))


def test_an_ungranted_name_without_its_alias_is_rejected() -> None:
    with pytest.raises(ValidationError, match=r"alias .*\['Task'\]"):
        ToolNameMap(names=_identity_names(), ungranted=frozenset({"Agent"}))


def test_an_ungranted_alias_without_its_target_is_rejected() -> None:
    with pytest.raises(ValidationError, match=r"alias .*\['Agent'\]"):
        ToolNameMap(names=_identity_names(), ungranted=frozenset({"Task"}))


def test_an_ungranted_name_outside_the_vocabulary_is_rejected() -> None:
    with pytest.raises(ValidationError, match=r"ungranted .*\['Spawn'\]"):
        ToolNameMap(names=_identity_names(), ungranted=frozenset({"Spawn"}))


class TestVersionRange:
    """The window a decoder was written for, compared on the leading dotted integers."""

    @pytest.mark.parametrize(
        ("version", "inside"),
        [
            ("2.0.0", True),
            ("2.1.278 (Claude Code)", True),
            ("1.9.9", False),
            ("3.0.0", False),
            ("2.9.9", True),
            ("unknown", False),
        ],
        ids=["at-the-minimum", "suffixed", "below", "at-the-ceiling", "under-the-ceiling", "unparseable"],
    )
    def test_the_half_open_window(self, version: str, inside: bool) -> None:
        assert VersionRange(minimum="2.0.0", below="3.0.0").contains(version) is inside

    def test_an_unbounded_range_contains_everything(self) -> None:
        assert VersionRange().contains("unknown") is True
        assert VersionRange().contains("2.1.278") is True

    @pytest.mark.parametrize(
        ("bounds", "version", "inside"),
        [
            ({"minimum": "2"}, "2.1.278", True),
            ({"minimum": "2"}, "1.99", False),
            ({"below": "2"}, "1.99", True),
            ({"below": "2"}, "2.0.0", False),
        ],
        ids=["floor-only-inside", "floor-only-outside", "ceiling-only-inside", "ceiling-only-outside"],
    )
    def test_one_bound_at_a_time(self, bounds: dict[str, str], version: str, inside: bool) -> None:
        assert VersionRange(**bounds).contains(version) is inside

    @pytest.mark.parametrize("bound", ["minimum", "below"])
    def test_a_bound_that_opens_with_no_digits_is_refused(self, bound: str) -> None:
        """A bound nothing can parse would disable the check instead of failing it."""
        with pytest.raises(ValidationError, match="must open with dotted integers"):
            VersionRange(**{bound: "v2.0.0"})

    def test_it_forbids_an_unknown_field(self) -> None:
        with pytest.raises(ValidationError):
            VersionRange(maximum="3.0.0")  # type: ignore[call-arg]

    @pytest.mark.parametrize(
        ("minimum", "below"),
        [("3.0.0", "2.0.0"), ("2.0.0", "2.0.0")],
        ids=["inverted", "empty"],
    )
    def test_a_window_that_admits_nothing_is_refused(self, minimum: str, below: str) -> None:
        """An empty window makes `contains` always False, which reads as "every version is wrong"."""
        with pytest.raises(ValidationError, match="admits no version"):
            VersionRange(minimum=minimum, below=below)

    def test_the_narrowest_usable_window_is_kept(self) -> None:
        assert VersionRange(minimum="2.0.0", below="2.0.1").contains("2.0.0") is True


class TestTheRunnerFields:
    def test_they_all_default(self) -> None:
        contract = stub_contract()
        assert contract.sdk_package is None
        assert contract.stall_seconds is None
        assert contract.version_range is None
        assert contract.empty_turn_exempt is False

    def test_a_contract_with_all_four_set_round_trips(self) -> None:
        contract = stub_contract(
            sdk_package="openai-codex",
            stall_seconds=120,
            version_range=VersionRange(minimum="2.0.0"),
            empty_turn_exempt=True,
        )
        assert HarnessContract.model_validate_json(contract.model_dump_json()) == contract

    @pytest.mark.parametrize(
        ("package", "raw_kind"), [(None, "cli_line"), ("openai-codex", "sdk_message")], ids=["cli", "sdk"]
    )
    def test_raw_kind_follows_sdk_package(self, package: str | None, raw_kind: str) -> None:
        """One fact: a stream stores SDK messages exactly when the contract names their package."""
        assert stub_contract(sdk_package=package).raw_kind == raw_kind

    @pytest.mark.parametrize("package", ["", "  ", " openai-codex"], ids=["empty", "spaces", "leading-space"])
    def test_a_blank_sdk_package_is_refused(self, package: str) -> None:
        """A name that is not a distribution name would make the header claim an SDK no replay can install."""
        with pytest.raises(ValidationError, match="sdk_package"):
            stub_contract(sdk_package=package)

    def test_raw_kind_is_not_a_field(self) -> None:
        """A contract that still names raw_kind is a record written before the field was derived."""
        with pytest.raises(ValidationError, match="raw_kind"):
            stub_contract(raw_kind="cli_line")

    def test_an_unmeasured_stall_budget_is_none_never_zero(self) -> None:
        """R04: zero seconds would arm the watchdog instantly; unmeasured is None."""
        assert HarnessContract.model_fields["stall_seconds"].default is None

    @pytest.mark.parametrize("seconds", [0, -1], ids=["zero", "negative"])
    def test_a_stall_budget_under_a_second_is_refused(self, seconds: int) -> None:
        """Zero or less arms the watchdog before the harness can print its first line."""
        with pytest.raises(ValidationError):
            stub_contract(stall_seconds=seconds)

    def test_the_shortest_stall_budget_is_one_second(self) -> None:
        assert stub_contract(stall_seconds=1).stall_seconds == 1


class TestSessionResume:
    """The dialog gate: a harness that cannot resume cannot hold a dialog."""

    def test_a_contract_that_says_nothing_cannot_resume(self) -> None:
        """A third-party kind opts IN: the default must refuse, never promise."""
        assert stub_contract().session_resume is False

    def test_it_round_trips_when_a_kind_declares_it(self) -> None:
        contract = stub_contract(session_resume=True)
        assert HarnessContract.model_validate_json(contract.model_dump_json()).session_resume is True


CLAUDE_LOGIN = (".claude/.credentials.json", ".claude/settings.json")


class TestTheHomeFiles:
    """The HOME-relative files an isolated driver copies from the host HOME."""

    def test_a_contract_that_says_nothing_lists_no_file(self) -> None:
        assert stub_contract().home_files == ()

    def test_the_claude_list_is_accepted(self) -> None:
        assert stub_contract(home_files=CLAUDE_LOGIN).home_files == CLAUDE_LOGIN

    def test_it_round_trips(self) -> None:
        contract = stub_contract(home_files=CLAUDE_LOGIN)
        assert HarnessContract.model_validate_json(contract.model_dump_json()) == contract

    @pytest.mark.parametrize(
        "entry",
        ["/etc/passwd", "../x", ".claude/../x", ".claude//x", "", ".claude/", ".claude\\x", "./x", ".", ".claude/\0x"],
        ids=[
            "absolute",
            "parent",
            "inner-parent",
            "empty-part",
            "empty",
            "trailing-slash",
            "backslash",
            "dot-prefix",
            "dot",
            "nul",
        ],
    )
    def test_a_path_that_is_not_a_plain_relative_path_is_refused(self, entry: str) -> None:
        with pytest.raises(ValidationError, match="home_files entry"):
            stub_contract(home_files=(entry,))


class TestTheLoginFiles:
    """The HOME-relative login files an isolated driver copies only when the login is the credential."""

    @pytest.mark.parametrize(
        "entry",
        ["../x", "/root/.codex", ".codex/", ".pi\\x"],
        ids=["parent", "absolute", "trailing-slash", "backslash"],
    )
    def test_a_path_that_is_not_a_plain_relative_path_is_refused_naming_login_files(self, entry: str) -> None:
        with pytest.raises(ValidationError, match="login_files entry") as caught:
            stub_contract(login_files=(entry,))
        assert "home_files" not in str(caught.value)


class TestTheHomeDirs:
    """The HOME-relative folders a harness writes its own state to, which a capture never copies out."""

    def test_a_contract_that_says_nothing_lists_no_folder(self) -> None:
        assert stub_contract().home_dirs == ()
        assert stub_contract().private_home_names == frozenset()

    @pytest.mark.parametrize(
        "entry",
        ["../x", "/root/.codex", ".codex/", ".pi\\x"],
        ids=["parent", "absolute", "trailing-slash", "backslash"],
    )
    def test_a_path_that_is_not_a_plain_relative_path_is_refused_naming_home_dirs(self, entry: str) -> None:
        with pytest.raises(ValidationError, match="home_dirs entry") as caught:
            stub_contract(home_dirs=(entry,))
        assert "home_files" not in str(caught.value)

    @pytest.mark.parametrize("field", ["home_files", "home_dirs"])
    @pytest.mark.parametrize(
        "entry", [".c*", ".codex?", ".[ab]x", ".pi/*"], ids=["star", "question", "bracket", "deep"]
    )
    def test_a_glob_character_is_refused_naming_its_field(self, field: str, entry: str) -> None:
        """A capture matches the ignore set with fnmatch, so ``.c*`` would drop every ``.c`` name."""
        with pytest.raises(ValidationError, match=rf"{field} entry .* must not hold '\*', '\?' or '\['"):
            stub_contract(**{field: (entry,)})

    def test_the_private_names_are_the_top_folders_of_both_lists(self) -> None:
        contract = stub_contract(home_files=(".claude/.credentials.json",), home_dirs=(".codex", ".pi/sessions"))
        assert contract.private_home_names == frozenset({".claude", ".codex", ".pi"})

    def test_a_login_file_alone_is_a_private_name(self) -> None:
        """A capture must not copy out a login file that only `login_files` lists."""
        assert stub_contract(login_files=(".y/login",)).private_home_names == frozenset({".y"})

    def test_it_round_trips(self) -> None:
        contract = stub_contract(home_dirs=(".codex", ".pi/sessions"))
        assert HarnessContract.model_validate_json(contract.model_dump_json()) == contract
