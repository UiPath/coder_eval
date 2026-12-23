"""``without_unset_legacy_keys``: a 0.12 key at its default is dropped, a set one is refused.

ADR 0030#migrate-drops-unset-0-12-keys.
"""

from __future__ import annotations

import copy
from types import MappingProxyType
from typing import Any, Literal

import pytest

from coder_eval.pipeline.legacy import reader
from coder_eval.pipeline.legacy.reader import UnheldLegacyValueError, without_unset_legacy_keys
from coder_eval.schema.inputs.agent_config import BaseAgentConfig


AGENT_DEFAULTS = {"context_window": None, "tool_output_token_limit": 10000, "sdk_options": {}}
DOCKER_DEFAULTS = {"egress_allowlist": [], "grading_network": None, "grading_egress_allowlist": []}


def _resolved(agent_type: str | None = "codex", **docker: Any) -> dict[str, Any]:
    return {
        "task_id": "t",
        "agent": {"type": agent_type, "model": "m", **copy.deepcopy(AGENT_DEFAULTS)},
        "sandbox": {"driver": "docker", "docker": {"image": "i", **copy.deepcopy(DOCKER_DEFAULTS), **docker}},
        "success_criteria": [{"type": "agent_judge", "agent": {"type": "codex", **copy.deepcopy(AGENT_DEFAULTS)}}],
    }


def test_every_key_at_its_default_is_dropped_on_a_copy() -> None:
    resolved = _resolved()
    before = copy.deepcopy(resolved)

    kept = without_unset_legacy_keys(resolved)

    assert kept == {
        "task_id": "t",
        "agent": {"type": "codex", "model": "m"},
        "sandbox": {"driver": "docker", "docker": {"image": "i"}},
        "success_criteria": [{"type": "agent_judge", "agent": {"type": "codex"}}],
    }
    assert resolved == before


def test_a_field_the_agent_type_still_has_is_left_for_validation() -> None:
    resolved = _resolved("claude-code")
    resolved["agent"] = {"type": "claude-code", "model": "m", "context_window": None, "sdk_options": {"effort": "low"}}
    resolved["success_criteria"][0]["agent"] = {"type": "claude-code", "sdk_options": {}}

    kept = without_unset_legacy_keys(resolved)

    assert kept["agent"] == {"type": "claude-code", "model": "m", "sdk_options": {"effort": "low"}}
    assert kept["success_criteria"][0]["agent"] == {"type": "claude-code", "sdk_options": {}}


def test_a_key_of_an_uninstalled_agent_type_is_left_for_validation() -> None:
    resolved = _resolved("no-such-kind")
    assert without_unset_legacy_keys(resolved)["agent"] == resolved["agent"]


def test_an_agent_with_no_type_drops_its_unset_keys() -> None:
    resolved = {"task_id": "t", "agent": {"model": "m", "context_window": None}}
    assert without_unset_legacy_keys(resolved) == {"task_id": "t", "agent": {"model": "m"}}


@pytest.mark.parametrize(
    ("kind", "path", "value"),
    [
        ("codex", ("agent", "context_window"), 200000),
        ("codex", ("agent", "tool_output_token_limit"), 20000),
        ("codex", ("agent", "sdk_options"), {"effort": "high"}),
        ("delegate", ("agent", "session_id"), "s-200000"),
        ("codex", ("sandbox", "docker", "egress_allowlist"), ["api.example.com"]),
        ("codex", ("sandbox", "docker", "grading_network"), "bridge"),
        ("codex", ("sandbox", "docker", "grading_egress_allowlist"), ["api.example.com"]),
        ("codex", ("success_criteria", 0, "agent", "context_window"), 200000),
    ],
    ids=[
        "context_window",
        "tool_output_token_limit",
        "sdk_options",
        "session_id",
        "egress_allowlist",
        "grading_network",
        "grading_egress_allowlist",
        "judge",
    ],
)
def test_a_set_key_is_refused_by_its_path_and_never_its_value(
    kind: str, path: tuple[str | int, ...], value: object
) -> None:
    resolved = _resolved(kind)
    block: Any = resolved
    for part in path[:-1]:
        block = block[part]
    block[path[-1]] = value

    with pytest.raises(UnheldLegacyValueError) as raised:
        without_unset_legacy_keys(resolved)

    dotted = ".".join(f"[{p}]" if isinstance(p, int) else p for p in path).replace(".[", "[")
    assert str(raised.value) == str(UnheldLegacyValueError(dotted))
    assert str(raised.value).startswith(f"{dotted} ")
    assert "example" not in str(raised.value)
    assert "200000" not in str(raised.value)
    assert "20000" not in str(raised.value)
    assert "high" not in str(raised.value)


def test_a_network_no_1_0_field_holds_is_refused_by_its_path() -> None:
    with pytest.raises(UnheldLegacyValueError, match=r"^sandbox\.docker\.network ") as raised:
        without_unset_legacy_keys(_resolved(network="llm_only"))
    assert "llm_only" not in str(raised.value)


def test_a_network_1_0_holds_is_kept() -> None:
    assert without_unset_legacy_keys(_resolved(network="bridge"))["sandbox"]["docker"] == {
        "image": "i",
        "network": "bridge",
    }


def test_a_key_of_the_same_name_in_another_block_is_kept() -> None:
    resolved = _resolved()
    resolved["agent"]["claude_settings"] = {"context_window": 200000}
    assert without_unset_legacy_keys(resolved)["agent"]["claude_settings"] == {"context_window": 200000}


@pytest.mark.parametrize(
    "resolved",
    [
        None,
        [],
        {"task_id": "t", "success_criteria": {"type": "agent_judge"}},
        {"task_id": "t", "agent": None, "sandbox": {"docker": None}, "success_criteria": [None, {"agent": None}]},
        {"task_id": "t", "sandbox": None},
    ],
    ids=["none", "list", "criteria-not-a-list", "blocks-not-dicts", "no-sandbox"],
)
def test_a_shape_with_no_block_to_read_is_returned_as_it_is(resolved: Any) -> None:
    assert without_unset_legacy_keys(resolved) == resolved


class _Fake(BaseAgentConfig):
    type: Literal["fake"]  # type: ignore[assignment]

    removed_keys = MappingProxyType(
        {"flag": "flag is not a field.", "derived": "derived is not a field.", "sdk_options": "not a field."}
    )
    legacy_unset_keys = MappingProxyType({"flag": True, "derived": ..., "sdk_options": ...})


@pytest.fixture
def fake_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reader, "kind_configs", lambda: {"fake": _Fake})


@pytest.mark.usefixtures("fake_kind")
def test_a_kinds_own_keys_are_dropped_at_their_default_or_at_any_value() -> None:
    resolved = {
        "task_id": "t",
        "agent": {"type": "fake", "flag": True, "derived": "anything", "sdk_options": {"x": 1}},
        "success_criteria": [{"type": "agent_judge", "agent": {"type": "fake", "derived": 3, "context_window": None}}],
    }
    assert without_unset_legacy_keys(resolved) == {
        "task_id": "t",
        "agent": {"type": "fake"},
        "success_criteria": [{"type": "agent_judge", "agent": {"type": "fake"}}],
    }


@pytest.mark.usefixtures("fake_kind")
def test_a_kinds_key_at_another_value_is_refused_by_its_path() -> None:
    with pytest.raises(UnheldLegacyValueError) as raised:
        without_unset_legacy_keys({"task_id": "t", "agent": {"type": "fake", "flag": False}})
    assert str(raised.value) == str(UnheldLegacyValueError("agent.flag"))
    assert "False" not in str(raised.value)


def test_another_kinds_key_is_left_for_validation() -> None:
    resolved = {"task_id": "t", "agent": {"type": "claude-code", "tool_output_token_limit": 10000}}
    assert without_unset_legacy_keys(resolved) == resolved
