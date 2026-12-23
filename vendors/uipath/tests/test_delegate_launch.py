"""The one process a Delegate turn runs as: its argv, its request on stdin and its upload."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from coder_eval.schema.records.execution import Isolation
from coder_eval.spi import BaseAgentConfig, LaunchSpec, Settings, vendor_mount_point
from coder_eval.testing.conformance import conformance_spec
from coder_eval_uipath.delegate import harness as harness_module
from coder_eval_uipath.delegate.config import DelegateAgentConfig
from coder_eval_uipath.delegate.contract import LIVE_CREDENTIAL_NAMES, NO_SUB_AGENTS
from coder_eval_uipath.delegate.harness import DelegateHarness
from coder_eval_uipath.delegate.launch import (
    SDK_ENTRY,
    build_launch,
    container_entry,
    host_path,
    install_modules,
    request,
    sdk_entry,
)
from coder_eval_uipath.delegate.settings import DelegateSettings


WORKSPACE = "/workspace/delegate"
HOME = "/home/agent"
ENTRY = "/opt/sdk/node_modules/@uipath/delegate-sdk/dist/index.mjs"
HOME_ID = "0123abcd"
"""The harness instance a launch names its merged skills folder by."""


@pytest.fixture(autouse=True)
def _hermetic_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """A `DelegateSettings` here reads only what the case gives it, never the shell's ``DELEGATE_`` names."""
    for name in DelegateSettings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


def _settings() -> DelegateSettings:
    """Every credential setting but the tenant slug, so a case can see that an unset one is left out."""
    return DelegateSettings(
        delegate_auth_token="tok-sentinel-2d9a",  # noqa: S106 — a fake
        delegate_tenant_id="tenant-sentinel-77",
        delegate_org_id="org-sentinel-41",
        delegate_org_slug="acme",
    )


def _spec(
    *,
    home: str | None = HOME,
    session: str | None = None,
    skill_roots: tuple[str, ...] = (),
    path_prepend: tuple[str, ...] = (),
    config: BaseAgentConfig | None = None,
    harness_settings: DelegateSettings | None = None,
    isolation: Isolation = "none",
    **fields: Any,
) -> LaunchSpec:
    return conformance_spec(
        config or DelegateAgentConfig(type="delegate", **fields),
        workspace_cwd=WORKSPACE,
        home=home,
        prompt="do the thing",
        session=session,
        skill_roots=skill_roots,
        path_prepend=path_prepend,
        harness_settings=harness_settings,
        isolation=isolation,
    )


def _options(spec: LaunchSpec) -> dict[str, Any]:
    config = spec.config
    assert isinstance(config, DelegateAgentConfig)
    return request(spec, config, DelegateSettings(), home_id=HOME_ID)["options"]


def _installed(root: Path) -> Path:
    entry = root / SDK_ENTRY
    entry.parent.mkdir(parents=True)
    entry.write_text("export class DelegateAgent {}\n")
    return entry.resolve()


def test_the_argv_is_node_over_the_uploaded_host_and_the_sdk_entry() -> None:
    assert build_launch(_spec(), entry=ENTRY, home_id=HOME_ID).argv == (
        "node",
        f"{HOME}/.coder_eval/delegate/host.mjs",
        ENTRY,
    )


def test_no_sdk_found_is_an_empty_entry_the_host_refuses() -> None:
    assert build_launch(_spec(), entry=None, home_id=HOME_ID).argv[2] == ""


def test_stdin_is_the_prompt_the_session_and_the_options() -> None:
    launch = build_launch(_spec(model="gpt_5_6_luna"), entry=ENTRY, home_id=HOME_ID)
    assert launch.stdin is not None
    assert json.loads(launch.stdin) == {
        "prompt": "do the thing",
        "sessionId": None,
        "options": {
            "workingDirectory": WORKSPACE,
            "enableComputerUse": False,
            "enableConnections": False,
            "toolSettings": NO_SUB_AGENTS,
            "model": "gpt_5_6_luna",
        },
    }


def test_the_one_upload_is_the_packaged_host() -> None:
    spec = _spec()
    packaged = files("coder_eval_uipath.delegate").joinpath("host.mjs").read_bytes()
    assert build_launch(spec, entry=ENTRY, home_id=HOME_ID).config_files == ((host_path(spec), packaged),)


class TestTheCredential:
    def test_the_credentials_hold_exactly_the_set_delegate_values(self) -> None:
        launch = build_launch(_spec(harness_settings=_settings()), entry=ENTRY, home_id=HOME_ID)
        assert launch.credentials == {
            "DELEGATE_AUTH_TOKEN": "tok-sentinel-2d9a",
            "DELEGATE_TENANT_ID": "tenant-sentinel-77",
            "DELEGATE_ORG_ID": "org-sentinel-41",
            "DELEGATE_ORG_SLUG": "acme",
        }
        assert set(launch.credentials or {}) <= set(LIVE_CREDENTIAL_NAMES)

    def test_no_setting_still_sends_an_empty_credentials_line(self) -> None:
        """The host's own ``config`` error then names each missing name."""
        assert build_launch(_spec(), entry=ENTRY, home_id=HOME_ID).credentials == {}

    def test_no_credential_value_is_in_the_request_the_env_or_the_repr(self) -> None:
        launch = build_launch(_spec(harness_settings=_settings(), model="gpt_5_6_luna"), entry=ENTRY, home_id=HOME_ID)
        assert launch.stdin is not None
        for value in (launch.credentials or {}).values():
            assert value not in launch.stdin.decode()
            assert value not in repr(launch)
        assert dict(launch.env) == {}

    def test_the_environment_and_the_backend_url_reach_the_options(self) -> None:
        settings = DelegateSettings(delegate_env="alpha", delegate_backend_url="https://b.example/x")
        options = request(_spec(), DelegateAgentConfig(type="delegate"), settings, home_id=HOME_ID)["options"]
        assert (options["environment"], options["backendUrl"]) == ("alpha", "https://b.example/x")

    def test_no_backend_setting_sends_no_backend_option(self) -> None:
        assert not {"environment", "backendUrl"} & set(_options(_spec()))


FILE_TOKEN = "file-tok-sentinel-5c1e"  # noqa: S105 — a fake
ENV_TOKEN = "env-tok-sentinel-9b30"  # noqa: S105 — a fake


def _token_sent(token_file: str | None, *, env_token: str | None = ENV_TOKEN) -> str | None:
    settings = DelegateSettings(delegate_auth_token=env_token, delegate_auth_token_file=token_file)
    return (build_launch(_spec(harness_settings=settings), entry=ENTRY, home_id=HOME_ID).credentials or {}).get(
        "DELEGATE_AUTH_TOKEN"
    )


class TestTheTokenFile:
    @pytest.mark.parametrize(
        "text",
        [f"{FILE_TOKEN}\n", f"UIPATH_URL=https://x\nUIPATH_ACCESS_TOKEN={FILE_TOKEN}\nUIPATH_TENANT_ID=t\n"],
        ids=["raw", "uip-login"],
    )
    def test_a_readable_file_wins_over_the_env_token(self, tmp_path: Path, text: str) -> None:
        token_file = tmp_path / ".auth"
        token_file.write_text(text, encoding="utf-8")
        assert _token_sent(str(token_file)) == FILE_TOKEN

    @pytest.mark.parametrize(
        "text",
        [f"\ufeff{FILE_TOKEN}\r\n", f"UIPATH_URL=https://x\r\nUIPATH_ACCESS_TOKEN={FILE_TOKEN}\r\n"],
        ids=["bom-crlf", "uip-login-crlf"],
    )
    def test_a_windows_written_file_gives_the_token(self, tmp_path: Path, text: str) -> None:
        token_file = tmp_path / ".auth"
        token_file.write_bytes(text.encode())
        assert _token_sent(str(token_file)) == FILE_TOKEN

    def test_an_entry_with_spaces_around_it_is_read(self, tmp_path: Path) -> None:
        token_file = tmp_path / ".auth"
        token_file.write_text(FILE_TOKEN, encoding="utf-8")
        assert _token_sent(os.pathsep.join([str(tmp_path / "missing"), f"  {token_file} "])) == FILE_TOKEN

    def test_the_file_alone_gives_the_token(self, tmp_path: Path) -> None:
        token_file = tmp_path / ".auth"
        token_file.write_text(FILE_TOKEN, encoding="utf-8")
        assert _token_sent(str(token_file), env_token=None) == FILE_TOKEN

    def test_the_first_readable_entry_of_the_list_wins(self, tmp_path: Path) -> None:
        second, third = tmp_path / "second", tmp_path / "third"
        second.write_text(FILE_TOKEN, encoding="utf-8")
        third.write_text("third-token", encoding="utf-8")
        listed = os.pathsep.join([str(tmp_path / "missing"), "", str(second), str(third)])
        assert _token_sent(listed) == FILE_TOKEN

    def test_no_readable_entry_falls_back_to_the_env_token(self, tmp_path: Path) -> None:
        assert _token_sent(os.pathsep.join([str(tmp_path / "a"), str(tmp_path)])) == ENV_TOKEN

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "  \n",
            "UIPATH_ACCESS_TOKEN=\nUIPATH_TENANT_ID=t\n",
            "UIPATH_URL=https://x\nUIPATH_REFRESH_TOKEN=r\n",
            "line-one\nline-two\n",
        ],
        ids=["empty", "blank", "no-value", "no-token-line", "two-lines"],
    )
    def test_a_file_that_holds_no_token_falls_back_to_the_env_token(self, tmp_path: Path, text: str) -> None:
        """A half-written file never sends an empty token."""
        token_file = tmp_path / ".auth"
        token_file.write_text(text, encoding="utf-8")
        assert _token_sent(str(token_file)) == ENV_TOKEN

    def test_a_rewrite_between_two_turns_reaches_the_second(self, tmp_path: Path) -> None:
        token_file = tmp_path / ".auth"
        token_file.write_text("first-token", encoding="utf-8")
        settings = DelegateSettings(delegate_auth_token_file=str(token_file))
        first = build_launch(_spec(harness_settings=settings), entry=ENTRY, home_id=HOME_ID).credentials
        token_file.write_text("UIPATH_ACCESS_TOKEN=second-token\n", encoding="utf-8")
        second = build_launch(_spec(harness_settings=settings), entry=ENTRY, home_id=HOME_ID).credentials
        assert ((first or {})["DELEGATE_AUTH_TOKEN"], (second or {})["DELEGATE_AUTH_TOKEN"]) == (
            "first-token",
            "second-token",
        )

    def test_the_file_token_is_in_no_env_argv_or_request(self, tmp_path: Path) -> None:
        token_file = tmp_path / ".auth"
        token_file.write_text(FILE_TOKEN, encoding="utf-8")
        settings = DelegateSettings(delegate_auth_token_file=str(token_file))
        launch = build_launch(_spec(harness_settings=settings), entry=ENTRY, home_id=HOME_ID)
        assert launch.stdin is not None
        assert FILE_TOKEN not in launch.stdin.decode()
        assert all(FILE_TOKEN not in part for part in launch.argv)
        assert dict(launch.env) == {}
        assert FILE_TOKEN not in repr(launch)

    def test_an_unreadable_file_logs_none_of_its_content(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        marker = "content-marker-e41f"
        undecodable = tmp_path / "binary"
        undecodable.write_bytes(b"\xff\xfe" + marker.encode() + b"\x80")
        with caplog.at_level(logging.DEBUG):
            sent = _token_sent(os.pathsep.join([str(undecodable), str(tmp_path / "missing")]))
        assert sent == ENV_TOKEN
        assert all(marker not in record.getMessage() for record in caplog.records)


class TestTheInteropUrl:
    URL = "http://localhost:5077"

    def _sent(self, isolation: Isolation, url: str | None) -> dict[str, Any]:
        spec = _spec(isolation=isolation)
        return request(
            spec, DelegateAgentConfig(type="delegate"), DelegateSettings(delegate_interop_url=url), home_id=HOME_ID
        )["options"]

    def test_a_local_environment_sends_the_url(self) -> None:
        assert self._sent("none", self.URL)["interopUrl"] == self.URL

    def test_a_container_never_sends_it(self) -> None:
        """In a container ``localhost`` is the container, so the URL would name no interop."""
        assert "interopUrl" not in self._sent("container", self.URL)

    def test_no_setting_sends_no_url(self) -> None:
        assert "interopUrl" not in self._sent("none", None)


def test_a_build_with_no_home_is_refused_by_name() -> None:
    with pytest.raises(ValueError, match="no agent HOME"):
        build_launch(_spec(home=None), entry=ENTRY, home_id=HOME_ID)


def test_another_kinds_config_is_refused() -> None:
    with pytest.raises(TypeError, match="takes DelegateAgentConfig"):
        build_launch(_spec(config=BaseAgentConfig(type="delegate")), entry=ENTRY, home_id=HOME_ID)


def test_the_session_is_the_one_the_previous_turn_reported() -> None:
    sent = request(_spec(session="s-1"), DelegateAgentConfig(type="delegate"), DelegateSettings(), home_id=HOME_ID)
    assert sent["sessionId"] == "s-1"


class TestTheOptions:
    @pytest.mark.parametrize(
        ("field", "value", "option"),
        [("model", "gpt_5_6_luna", "model"), ("effort", "high", "effort"), ("project_id", "p-1", "projectId")],
    )
    def test_a_set_field_is_sent_and_an_unset_one_is_not(self, field: str, value: str, option: str) -> None:
        assert _options(_spec(**{field: value}))[option] == value
        assert option not in _options(_spec())

    def test_computer_use_is_sent_as_configured(self) -> None:
        assert _options(_spec(enable_computer_use=True))["enableComputerUse"] is True

    def test_connections_are_always_off(self) -> None:
        assert _options(_spec(model="gpt_5_6_luna", enable_computer_use=True))["enableConnections"] is False

    @pytest.mark.parametrize("fields", [{}, {"model": "gpt_5_6_luna", "enable_computer_use": True, "effort": "high"}])
    def test_sub_agents_are_always_off(self, fields: dict[str, Any]) -> None:
        assert _options(_spec(**fields))["toolSettings"] == NO_SUB_AGENTS == {"agentTypes": []}

    def test_the_path_prepend_reaches_the_shell_tool(self) -> None:
        assert _options(_spec(path_prepend=("/opt/bin", "/x/bin")))["shellPathPrepend"] == ["/opt/bin", "/x/bin"]
        assert "shellPathPrepend" not in _options(_spec())

    def test_one_skill_root_is_the_bundled_skills_path(self) -> None:
        spec = _spec(skill_roots=("/staged/plugins/skills",))
        sent = request(spec, DelegateAgentConfig(type="delegate"), DelegateSettings(), home_id=HOME_ID)
        assert sent["options"]["bundledSkillsPath"] == "/staged/plugins/skills"
        assert "skillRoots" not in sent

    def test_two_skill_roots_go_to_the_host_to_merge(self, caplog: pytest.LogCaptureFixture) -> None:
        """The SDK takes one skills folder, and tempdir offers each source's roots: the host copies them
        into the one folder of this harness instance."""
        spec = _spec(skill_roots=("/src/a/skills", "/src/b"))
        with caplog.at_level(logging.WARNING):
            sent = request(spec, DelegateAgentConfig(type="delegate"), DelegateSettings(), home_id=HOME_ID)
        assert sent["skillRoots"] == ["/src/a/skills", "/src/b"]
        assert sent["options"]["bundledSkillsPath"] == f"{HOME}/.coder_eval/delegate/skills/{HOME_ID}"
        assert caplog.records == []

    def test_one_root_that_is_a_skill_goes_to_the_host_to_merge(self, tmp_path: Path) -> None:
        """The SDK reads only the sub-folders of its skills folder, so a root that is one skill is copied into it."""
        (tmp_path / "SKILL.md").write_text("---\nname: solo\ndescription: d\n---\n", encoding="utf-8")
        sent = request(
            _spec(skill_roots=(str(tmp_path),)),
            DelegateAgentConfig(type="delegate"),
            DelegateSettings(),
            home_id=HOME_ID,
        )
        assert sent.get("skillRoots") == [str(tmp_path)]
        assert sent["options"]["bundledSkillsPath"] == f"{HOME}/.coder_eval/delegate/skills/{HOME_ID}"

    def test_one_root_in_a_container_is_the_bundled_skills_path(self, tmp_path: Path) -> None:
        """Under docker the root is the staged folder of skills, and the host's files are not the container's."""
        (tmp_path / "SKILL.md").write_text("---\nname: solo\ndescription: d\n---\n", encoding="utf-8")
        spec = _spec(skill_roots=(str(tmp_path),), isolation="container")
        sent = request(spec, DelegateAgentConfig(type="delegate"), DelegateSettings(), home_id=HOME_ID)
        assert sent["options"]["bundledSkillsPath"] == str(tmp_path)
        assert "skillRoots" not in sent

    def test_no_skill_root_sends_no_bundled_skills_path(self) -> None:
        assert "bundledSkillsPath" not in _options(_spec())

    def test_max_steps_is_never_sent(self) -> None:
        """The SDK does not stop at ``maxSteps``, so only the runner's caps stop a turn."""
        assert "maxSteps" not in _options(_spec(model="gpt_5_6_luna"))


class TestTheSdkSearch:
    def test_an_explicit_file_wins(self, tmp_path: Path) -> None:
        explicit = _installed(tmp_path / "explicit")
        _installed(tmp_path / "root")
        environ = {"DELEGATE_SDK_PATH": str(explicit), "DELEGATE_SDK_NODE_MODULES": str(tmp_path / "root")}
        assert sdk_entry(environ, tmp_path, tmp_path) == explicit

    def test_an_explicit_file_that_is_missing_finds_nothing_and_never_another_install(self, tmp_path: Path) -> None:
        _installed(tmp_path)
        assert sdk_entry({"DELEGATE_SDK_PATH": str(tmp_path / "missing.mjs")}, tmp_path, tmp_path) is None

    def test_the_install_root_is_second(self, tmp_path: Path) -> None:
        found = _installed(tmp_path / "root")
        assert sdk_entry({"DELEGATE_SDK_NODE_MODULES": str(tmp_path / "root")}, tmp_path, tmp_path) == found

    def test_an_install_root_with_no_sdk_finds_nothing(self, tmp_path: Path) -> None:
        _installed(tmp_path)
        assert sdk_entry({"DELEGATE_SDK_NODE_MODULES": str(tmp_path / "empty")}, tmp_path, tmp_path) is None

    def test_the_walk_goes_up_from_a_nested_directory(self, tmp_path: Path) -> None:
        found = _installed(tmp_path)
        nested = tmp_path / "a" / "b"
        nested.mkdir(parents=True)
        assert sdk_entry({}, nested, tmp_path / "elsewhere") == found

    def test_home_is_the_last_place(self, tmp_path: Path) -> None:
        found = _installed(tmp_path / "home")
        cwd = tmp_path / "work"
        cwd.mkdir()
        assert sdk_entry({}, cwd, tmp_path / "home") == found

    def test_nothing_installed_finds_nothing(self, tmp_path: Path) -> None:
        assert sdk_entry({}, tmp_path, tmp_path) is None


class TestTheInstallModules:
    def test_the_standard_layout_gives_the_node_modules_dir_not_its_parent(self, tmp_path: Path) -> None:
        assert install_modules(tmp_path / SDK_ENTRY) == tmp_path / "node_modules"

    def test_an_entry_outside_any_node_modules_gives_none(self, tmp_path: Path) -> None:
        assert install_modules(tmp_path / "sdk" / "dist" / "index.mjs") is None

    def test_a_nested_node_modules_gives_the_nearest(self, tmp_path: Path) -> None:
        nested = tmp_path / "node_modules" / "a" / SDK_ENTRY
        assert install_modules(nested) == tmp_path / "node_modules" / "a" / "node_modules"


class TestTheContainerEntry:
    def test_an_entry_under_the_vendor_dir_is_under_its_mount_point(self, tmp_path: Path) -> None:
        vendor = tmp_path / "node_modules"
        assert container_entry(tmp_path / SDK_ENTRY, vendor) == (
            f"{vendor_mount_point(vendor)}/@uipath/delegate-sdk/dist/index.mjs"
        )

    def test_no_vendor_dir_gives_none(self, tmp_path: Path) -> None:
        assert container_entry(tmp_path / SDK_ENTRY, None) is None

    def test_an_entry_outside_the_vendor_dir_gives_none(self, tmp_path: Path) -> None:
        assert container_entry(tmp_path / "elsewhere" / "index.mjs", tmp_path / "node_modules") is None


@dataclass(frozen=True)
class _EnvWith:
    """An environment stub that holds only what the probe reads: the mapping, the vendor dir and the isolation."""

    environ: Mapping[str, str]
    vendor_dir: Path | None = None
    isolation: str = "none"

    @property
    def spec(self) -> SimpleNamespace:
        return SimpleNamespace(environ=self.environ, vendor_dir=self.vendor_dir)

    @property
    def capabilities(self) -> SimpleNamespace:
        return SimpleNamespace(isolation=self.isolation)


class TestTheHarness:
    async def test_the_launch_uses_the_sdk_the_environment_names(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The environment's mapping decides, never the shell coder-eval itself runs in."""
        entry = _installed(tmp_path / "env")
        monkeypatch.setenv("DELEGATE_SDK_PATH", str(_installed(tmp_path / "shell")))
        probed: list[str] = []

        async def probe_executable(*_: object, args: tuple[str, ...], **__: object) -> str:
            assert "--version" not in args, "a test-only flag must not reach the production argv"
            assert args[-1] == str(entry), "the probe argv ends with the SDK entry"
            probed.append(args[2])
            return "1.202.0"

        monkeypatch.setattr(harness_module, "probe_executable", probe_executable)
        harness = DelegateHarness()
        assert await harness.probe(_EnvWith({"DELEGATE_SDK_PATH": str(entry)})) == "1.202.0"  # type: ignore[arg-type]
        assert probed == [str(entry)]
        assert harness.launch(_spec()).argv[2] == str(entry)

    async def test_no_sdk_is_no_version(self, tmp_path: Path) -> None:
        """The probe never runs Node over a missing entry; the host's own error names the fix."""
        harness = DelegateHarness()
        missing = _EnvWith({"DELEGATE_SDK_PATH": str(tmp_path / "missing.mjs")})
        assert await harness.probe(missing) is None  # type: ignore[arg-type]
        assert harness.launch(_spec()).argv[2] == ""

    async def test_in_a_container_the_launch_names_the_entry_under_the_mount(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        entry = _installed(tmp_path / "host")
        vendor = DelegateHarness.vendor_dir({"DELEGATE_SDK_PATH": str(entry)})
        assert vendor == entry.parents[3]

        async def probe_executable(*_: object, args: tuple[str, ...], **__: object) -> str:
            return "1.202.0"

        monkeypatch.setattr(harness_module, "probe_executable", probe_executable)
        harness = DelegateHarness()
        env = _EnvWith({"DELEGATE_SDK_PATH": str(entry)}, vendor_dir=vendor, isolation="container")
        assert await harness.probe(env) == "1.202.0"  # type: ignore[arg-type]
        assert harness.launch(_spec()).argv[2] == f"{vendor_mount_point(vendor)}/@uipath/delegate-sdk/dist/index.mjs"

    async def test_in_a_container_with_no_mount_there_is_no_version(self, tmp_path: Path) -> None:
        entry = _installed(tmp_path / "host")
        harness = DelegateHarness()
        env = _EnvWith({"DELEGATE_SDK_PATH": str(entry)}, isolation="container")
        assert await harness.probe(env) is None  # type: ignore[arg-type]

    def test_no_sdk_names_no_vendor_dir(self, tmp_path: Path) -> None:
        assert DelegateHarness.vendor_dir({"DELEGATE_SDK_PATH": str(tmp_path / "missing.mjs")}) is None

    def test_a_launch_before_a_probe_has_no_entry(self) -> None:
        assert DelegateHarness().launch(_spec()).argv[2] == ""

    def test_each_instance_merges_into_its_own_skills_folder_and_keeps_it(self) -> None:
        """On tempdir the agent HOME is the host's, which replicates share."""
        spec = _spec(skill_roots=("/src/a/skills", "/src/b"))

        def folder(harness: DelegateHarness) -> str:
            stdin = harness.launch(spec).stdin
            assert stdin is not None
            return json.loads(stdin)["options"]["bundledSkillsPath"]

        first, second = DelegateHarness(), DelegateHarness()
        assert folder(first) != folder(second)
        assert folder(first) == folder(first)

    def test_preflight_refuses_nothing(self) -> None:
        assert DelegateHarness.preflight(DelegateAgentConfig(type="delegate"), Settings(), None) == []

    def test_the_kind_hosts_no_in_process_tool(self) -> None:
        assert DelegateHarness.hosts_in_process_tools is False
