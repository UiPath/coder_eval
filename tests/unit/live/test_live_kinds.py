"""The live suite's own table, checked where no model call is needed.

`tests/live/harness/conftest.py` drives whichever kind the module under test names, so a
generalisation that quietly built one kind's harness for every module would be caught only by a
live turn — a real bill, and only for whoever ran it. These cases ask the same question for
nothing.
"""

from __future__ import annotations

from importlib.util import find_spec
from pathlib import Path

import pytest

from coder_eval.harness.registry import registry
from tests.live.harness.conftest import LIVE_KINDS, LiveKind, harness_for, host_login, live_environ, live_secrets


KINDS = sorted(LIVE_KINDS)
UNINSTALLED = set() if find_spec("coder_eval_uipath") else {"delegate"}
"""The kinds the `[uipath]` extra registers, when this venv lacks it."""


def test_the_table_names_only_registered_kinds() -> None:
    wanted = set(LIVE_KINDS) - UNINSTALLED
    assert wanted <= set(registry()), sorted(wanted - set(registry()))


def test_there_are_kinds_to_check() -> None:
    """An empty table would make every case below vacuous."""
    assert KINDS == [
        "antigravity",
        "claude-code",
        "codex",
        "delegate",
        "freehand",
        "grok-build",
        "opencode",
        "pi",
    ]


@pytest.mark.parametrize("kind", KINDS)
def test_a_live_session_builds_the_kind_it_names(kind: str) -> None:
    if kind in UNINSTALLED:
        pytest.skip(f"{kind} needs the [uipath] extra")
    assert harness_for(kind).kind == kind


@pytest.mark.parametrize("kind", KINDS)
def test_every_kind_states_where_its_model_comes_from(kind: str) -> None:
    """Either a variable names it or the table does, never neither: a live run needs a model."""
    live = LIVE_KINDS[kind]
    assert (live.model.fixed is None) != (live.model.variable is None), live


@pytest.mark.parametrize("kind", KINDS)
def test_every_kind_wants_at_least_one_complete_credential_set(kind: str) -> None:
    live = LIVE_KINDS[kind]
    assert live.credentials
    assert all(alternative for alternative in live.credentials)
    assert live.names, "a container is told which names to forward, so there must be some"


@pytest.mark.parametrize("kind", KINDS)
def test_the_recorder_can_name_every_value_it_handed_the_child(kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """An Azure key is undelimited hex, so the scrub is told the values rather than a shape."""
    live = LIVE_KINDS[kind]
    for name in live.endpoints:
        monkeypatch.delenv(name, raising=False)
    for ordinal, name in enumerate(live.secret_names):
        monkeypatch.setenv(name, f"fabricated-secret-{ordinal}")
    assert live_secrets(live) == tuple(f"fabricated-secret-{ordinal}" for ordinal, _ in enumerate(live.secret_names))


def test_the_recorder_also_refuses_the_host_of_the_endpoint_it_handed_the_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider URL is no credential, but its host names the account's own resource.

    The endpoint travels to the harness in the thread options rather than the environment, so no
    credential name reaches it, and a bare host quoted back in an error text matches no pattern.
    """
    live = LIVE_KINDS["codex"]
    monkeypatch.setenv("CODEX_API_KEY", "fabricated-secret-0")
    monkeypatch.setenv("CODEX_BASE_URL", "https://fabricated-resource.example.test/openai/v1")
    assert live_secrets(live) == ("fabricated-secret-0", "fabricated-resource.example.test")


def test_an_endpoint_that_is_not_set_adds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    live = LIVE_KINDS["codex"]
    monkeypatch.setenv("CODEX_API_KEY", "fabricated-secret-0")
    monkeypatch.delenv("CODEX_BASE_URL", raising=False)
    assert live_secrets(live) == ("fabricated-secret-0",)


def test_an_endpoint_is_never_forwarded_to_a_container() -> None:
    """Only a credential name is forwarded; the endpoint reaches the harness another way."""
    for live in LIVE_KINDS.values():
        assert not set(live.endpoints) & set(live.names), live


@pytest.mark.parametrize("kind", KINDS)
def test_what_a_container_forwards_is_a_subset_of_what_the_run_needs(kind: str) -> None:
    """A kind whose plugin hands the key over its own channel forwards no key (arch#antigravity)."""
    live = LIVE_KINDS[kind]
    assert set(live.forwarded) <= set(live.names) | set(live.plain)
    assert live.forwarded == (*(live.names if live.in_environment else ()), *live.plain)


def test_a_plain_name_reaches_the_child_and_is_never_masked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The Delegate SDK install is forwarded, and a recording may quote it; the token is not forwarded."""
    live = LIVE_KINDS["delegate"]
    for name in live.names:
        monkeypatch.setenv(name, f"fabricated-{name}")
    monkeypatch.setenv("DELEGATE_SDK_NODE_MODULES", "/opt/sdk")
    environ = live_environ(tmp_path, live)
    assert environ["DELEGATE_SDK_NODE_MODULES"] == "/opt/sdk"
    assert not set(live.names) & set(environ)
    assert "/opt/sdk" not in live_secrets(live)


def test_the_key_the_sdk_hands_over_never_enters_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """It is still a secret the recorder refuses, and still gates the run; it just travels alone."""
    live = LIVE_KINDS["antigravity"]
    monkeypatch.setenv("GEMINI_API_KEY", "fabricated-secret-0")
    assert live.forwarded == ()
    assert live_secrets(live) == ("fabricated-secret-0",)
    assert "GEMINI_API_KEY" not in live_environ(Path("/home/agent"), live)


class TestTheHostLogin:
    """On the local driver the HOME is the host's, so the CLI's own login check decides."""

    @staticmethod
    def _kind(check: tuple[str, ...] | None) -> LiveKind:
        return LiveKind(credentials=(), model=LIVE_KINDS["claude-code"].model, login_check=check)

    def test_a_check_that_exits_zero_is_a_login(self) -> None:
        assert host_login(self._kind(("true",)))

    def test_a_check_that_fails_is_no_login(self) -> None:
        assert not host_login(self._kind(("false",)))

    def test_no_check_or_no_binary_is_no_login(self) -> None:
        assert not host_login(self._kind(None))
        assert not host_login(self._kind(("no-such-binary-coder-eval",)))


class TestTheRealHomeEnviron:
    """The macOS keychain login is found by the login user, so a real-HOME run carries it."""

    def test_a_run_on_the_real_home_carries_the_user(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("USER", "someone")
        assert live_environ(Path.home(), LIVE_KINDS["claude-code"], host_user=True)["USER"] == "someone"

    def test_a_run_on_its_own_home_does_not(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv("USER", "someone")
        assert "USER" not in live_environ(tmp_path / "host-home", LIVE_KINDS["claude-code"])
