"""`build_launch` and the `FreehandHarness` hooks: the argv, the env, the uploaded ``config.json``, the
key order, what `plan` refuses and the version probe.

The config file is read back with `json.loads`, so a case asserts what Freehand reads, not the text.
The fake child of the conformance suite reads the uploaded file back out of the environment.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from coder_eval.spi import (
    ApiBackend,
    BaseAgentConfig,
    BedrockRoute,
    CliHarness,
    CliLaunch,
    Environment,
    FollowedFile,
    LaunchSpec,
    LiteLLMRoute,
    Settings,
)
from coder_eval_freehand import harness as harness_module
from coder_eval_freehand.config import FreehandAgentConfig
from coder_eval_freehand.contract import CONFIG_JSON, CONTRACT, HOME_VAR, ZDOTDIR_VAR
from coder_eval_freehand.harness import API_PATH, FreehandHarness
from coder_eval_freehand.launch import SKILLS_SCRIPT, build_launch
from coder_eval_freehand.settings import FreehandSettings


HOME = "/home/agent"
HOME_ID = "0123abcd"
FREEHAND_HOME = f"{HOME}/.coder_eval/freehand/{HOME_ID}"
"""The paths a case asserts about, named here rather than read off a shared fixture."""

HAIKU = "claude-haiku-4-5-20251001"
EU = BedrockRoute(region="eu-north-1", model="eu.anthropic.claude-route-model-v1:0")
BEDROCK_TOKEN = "bedrock-token"  # noqa: S105 — a fake value the launch env is read back for
GATEWAY_MODEL = "deepseek.v3.2"
GATEWAY = LiteLLMRoute(model=GATEWAY_MODEL)
GATEWAY_TOKEN = "gateway-token"  # noqa: S105 — a fake value the launch env is read back for
AZURE = "https://fabricated-resource.example.test/openai/v1"
AZURE_SETTINGS = FreehandSettings(freehand_openai_base_url=AZURE)
PASSWORD_URL = FreehandSettings(freehand_openai_base_url="https://user:secretword@h/v1")


def _launch(spec: LaunchSpec) -> CliLaunch:
    return build_launch(spec, home_id=HOME_ID)


def _argv(spec: LaunchSpec) -> tuple[str, ...]:
    return _launch(spec).argv


def _attached(argv: Sequence[str], flag: str) -> str:
    """The value of the one ``flag=value`` element."""
    [value] = [token.removeprefix(f"{flag}=") for token in argv if token.startswith(f"{flag}=")]
    return value


def _bedrock_settings() -> Settings:
    return Settings(api_backend=ApiBackend.BEDROCK, aws_bearer_token_bedrock=BEDROCK_TOKEN)


def _gateway_settings() -> Settings:
    return Settings(
        api_backend=ApiBackend.LITELLM, litellm_base_url="http://proxy:4000/", litellm_auth_token=GATEWAY_TOKEN
    )


class TestArgv:
    def test_the_direct_anthropic_argv(self, spec: Callable[..., LaunchSpec]) -> None:
        launch = _launch(spec(model=HAIKU, prompt="the task", harness_settings=AZURE_SETTINGS))
        assert launch.argv == (
            "freehand",
            "-p",
            "-",
            "--json",
            "--provider=anthropic",
            f"--model={HAIKU}",
            "--api-key-env=ANTHROPIC_API_KEY",
        )
        assert launch.stdin == b"the task"
        assert launch.credentials is None

    def test_the_direct_openai_argv_names_the_openai_key_and_no_endpoint(self, spec: Callable[..., LaunchSpec]) -> None:
        assert _argv(spec(model="gpt-6-luna", provider="openai")) == (
            "freehand",
            "-p",
            "-",
            "--json",
            "--provider=openai-responses",
            "--model=gpt-6-luna",
            "--api-key-env=OPENAI_API_KEY",
        )

    def test_the_direct_openai_argv_names_the_endpoint_setting(self, spec: Callable[..., LaunchSpec]) -> None:
        assert _argv(spec(model="gpt-6-luna", provider="openai", harness_settings=AZURE_SETTINGS)) == (
            "freehand",
            "-p",
            "-",
            "--json",
            "--provider=openai-responses",
            "--model=gpt-6-luna",
            f"--api-base={AZURE}",
            "--api-key-env=OPENAI_API_KEY",
        )

    def test_no_model_sends_no_model_flag(self, spec: Callable[..., LaunchSpec]) -> None:
        """`test_every_kind_is_built` launches with no model, which preflight refuses at `plan`."""
        assert not any(token.startswith("--model") for token in _argv(spec()))

    def test_a_session_resumes_last_and_keeps_the_provider_flags(self, spec: Callable[..., LaunchSpec]) -> None:
        argv = _argv(spec(model=HAIKU, session="20261218-x"))
        assert argv[-1] == "--resume=20261218-x"
        assert argv[4:-1] == ("--provider=anthropic", f"--model={HAIKU}", "--api-key-env=ANTHROPIC_API_KEY")

    def test_no_session_means_no_resume_flag(self, spec: Callable[..., LaunchSpec]) -> None:
        assert not any(token.startswith("--resume") for token in _argv(spec(model=HAIKU)))

    def test_a_model_that_starts_with_a_hyphen_is_attached(self, spec: Callable[..., LaunchSpec]) -> None:
        assert _attached(_argv(spec(model="-x")), "--model") == "-x"

    def test_another_kinds_config_is_refused(self, spec: Callable[..., LaunchSpec]) -> None:
        with pytest.raises(TypeError, match="takes FreehandAgentConfig"):
            _argv(spec(config=BaseAgentConfig(type="not-freehand")))

    def test_a_build_with_no_home_is_refused_by_name(self, spec: Callable[..., LaunchSpec]) -> None:
        with pytest.raises(ValueError, match="no agent HOME"):
            _argv(spec(model=HAIKU, home=None))


class TestTheSkillsWrapper:
    def test_the_skill_roots_are_positional_arguments_of_the_wrapper(self, spec: Callable[..., LaunchSpec]) -> None:
        argv = _argv(spec(model=HAIKU, skill_roots=("/s/one", "/s two")))
        assert argv == (
            "/bin/sh",
            "-c",
            SKILLS_SCRIPT,
            "freehand-skills",
            f"{FREEHAND_HOME}/skills",
            "/s/one",
            "/s two",
            "--",
            *_argv(spec(model=HAIKU)),
        )
        assert "/s" not in SKILLS_SCRIPT

    def test_no_skill_root_starts_freehand_directly(self, spec: Callable[..., LaunchSpec]) -> None:
        assert _argv(spec(model=HAIKU))[0] == "freehand"


NODE = shutil.which("node")

MAIN_GUARD = (
    'import { fileURLToPath } from "node:url";\n'
    'console.log(fileURLToPath(import.meta.url) === process.argv[1] ? "main ran" : "guard skipped main");\n'
)
"""A Node script's usual main guard: Node gives ``import.meta.url`` as the real path, ``argv[1]`` as typed."""


def _skill(root: Path, name: str, *, says: str = "") -> Path:
    """A skill folder ``name`` under ``root`` whose ``SKILL.md`` names ``says``, so a case can tell two apart."""
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(f"# {name} {says}\n", encoding="utf-8")
    return folder


def _wrapped(
    dest: Path, *roots: Path, command: Sequence[str] = ("true",), check: bool = True
) -> subprocess.CompletedProcess[str]:
    """`SKILLS_SCRIPT` under ``/bin/sh``, as the launch argv runs it."""
    return subprocess.run(
        ["/bin/sh", "-c", SKILLS_SCRIPT, "freehand-skills", str(dest), *map(str, roots), "--", *command],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=check,
    )


@pytest.mark.skipif(os.name == "nt", reason="the wrapper is a /bin/sh script")
class TestTheSkillsCopies:
    """The wrapper copies each skill folder (ADR 0025#freehand-skills-copied)."""

    def test_each_skill_is_a_folder_and_the_later_root_wins(self, tmp_path: Path) -> None:
        _skill(tmp_path / "a", "alpha", says="a")
        _skill(tmp_path / "a", "beta", says="a")
        (tmp_path / "a" / "notes").mkdir()
        _skill(tmp_path / "b", "alpha", says="b")
        done = _wrapped(tmp_path / "dest", tmp_path / "a", tmp_path / "b", command=("printf", "%s", "ran"))
        assert done.stdout == "ran"
        skills = tmp_path / "dest"
        assert sorted(entry.name for entry in skills.iterdir()) == ["alpha", "beta"]
        assert not any(entry.is_symlink() for entry in skills.iterdir())
        assert (skills / "alpha" / "SKILL.md").read_text(encoding="utf-8") == "# alpha b\n"
        assert (skills / "beta" / "SKILL.md").read_text(encoding="utf-8") == "# beta a\n"

    def test_a_root_that_is_one_skill_is_copied_as_one_folder(self, tmp_path: Path) -> None:
        """A sub-folder of that root with its own ``SKILL.md`` is part of the copy, not a skill apart."""
        root = _skill(tmp_path / "src", "solo skill", says="root")
        _skill(root, "inner")
        _wrapped(tmp_path / "dest", root)
        copy = tmp_path / "dest" / "solo skill"
        assert [entry.name for entry in (tmp_path / "dest").iterdir()] == ["solo skill"]
        assert not copy.is_symlink()
        assert (copy / "SKILL.md").read_text(encoding="utf-8") == "# solo skill root\n"
        assert (copy / "inner" / "SKILL.md").is_file()
        assert not (tmp_path / "dest" / "inner").exists()

    def test_the_next_turn_replaces_the_agents_edits(self, tmp_path: Path) -> None:
        _skill(tmp_path / "root", "alpha", says="root")
        copy = tmp_path / "dest" / "alpha"
        _wrapped(tmp_path / "dest", tmp_path / "root")
        (copy / "SKILL.md").write_text("# edited by the agent\n", encoding="utf-8")
        (copy / "extra.txt").write_text("added by the agent\n", encoding="utf-8")
        _wrapped(tmp_path / "dest", tmp_path / "root")
        assert (copy / "SKILL.md").read_text(encoding="utf-8") == "# alpha root\n"
        assert not (copy / "extra.txt").exists()

    def test_a_skill_folder_that_is_a_link_is_copied_as_a_folder(self, tmp_path: Path) -> None:
        real = _skill(tmp_path / "elsewhere", "alpha")
        (tmp_path / "root").mkdir()
        (tmp_path / "root" / "alpha").symlink_to(real, target_is_directory=True)
        _wrapped(tmp_path / "dest", tmp_path / "root")
        assert not (tmp_path / "dest" / "alpha").is_symlink()
        assert (tmp_path / "dest" / "alpha" / "SKILL.md").is_file()

    def test_a_link_inside_a_skill_stays_a_link(self, tmp_path: Path) -> None:
        folder = _skill(tmp_path / "root", "alpha")
        (tmp_path / "shared.md").write_text("shared\n", encoding="utf-8")
        (folder / "shared.md").symlink_to(tmp_path / "shared.md")
        _wrapped(tmp_path / "dest", tmp_path / "root")
        assert (tmp_path / "dest" / "alpha" / "shared.md").readlink() == tmp_path / "shared.md"

    @pytest.mark.skipif(os.name != "nt" and os.geteuid() == 0, reason="root reads a file of mode 000")
    def test_a_skill_that_cannot_be_copied_stops_the_wrapper_before_the_command(self, tmp_path: Path) -> None:
        """``cp``'s own line names the file inside the folder, on BSD and on GNU ``cp``."""
        folder = _skill(tmp_path / "root", "alpha")
        unreadable = folder / "secret.md"
        unreadable.write_text("x\n", encoding="utf-8")
        unreadable.chmod(0)
        try:
            done = _wrapped(tmp_path / "dest", tmp_path / "root", command=("printf", "%s", "ran"), check=False)
        finally:
            unreadable.chmod(0o600)
        assert done.returncode != 0
        assert done.stdout == ""
        assert str(folder) in done.stderr

    @pytest.mark.skipif(NODE is None, reason="needs node on PATH")
    def test_a_guarded_node_script_runs_its_main(self, tmp_path: Path) -> None:
        """Through a link, ``import.meta.url`` and ``argv[1]`` name two paths, and the guard skips main."""
        folder = _skill(tmp_path / "root", "alpha")
        (folder / "main.mjs").write_text(MAIN_GUARD, encoding="utf-8")
        assert NODE is not None
        done = _wrapped(
            tmp_path / "dest", tmp_path / "root", command=(NODE, str(tmp_path / "dest" / "alpha" / "main.mjs"))
        )
        assert done.stdout.strip() == "main ran"


class TestTheHome:
    def test_the_env_and_the_upload_name_one_freehand_home(self, spec: Callable[..., LaunchSpec]) -> None:
        launch = _launch(spec(model=HAIKU))
        assert launch.env == {"FREEHAND_HOME": FREEHAND_HOME, "ANTHROPIC_AUTH_TOKEN": ""}
        [(path, body)] = launch.config_files
        assert path == f"{FREEHAND_HOME}/config.json"
        expected = {"cache_keepalive_s": 0, "unbounded_connection_retries": False, "stream_idle_timeout_ms": 120000}
        assert json.loads(body) == expected == CONFIG_JSON

    def test_the_launch_follows_the_session_journals_of_its_own_home(self, spec: Callable[..., LaunchSpec]) -> None:
        """No flag names the session folder, so the path is a pattern under the replicate's own home."""
        launch = _launch(spec(model=HAIKU, session="20261218-x"))
        assert launch.follow == (FollowedFile("journal", f"{FREEHAND_HOME}/sessions/*/log/journal.jsonl"),)

    def test_the_stream_timeout_is_below_the_stall_limit(self) -> None:
        """Freehand connects a silent stream again before the runner calls the turn stalled
        (ADR 0025#freehand-home-per-replicate)."""
        stall_ms = CONTRACT.stall_seconds * 1000  # noqa: R05 reason: the kit exports no unit conversion, and this test compares two contract values docs/adr/0025-the-freehand-harness.md#freehand-home-per-replicate
        assert CONFIG_JSON["stream_idle_timeout_ms"] < stall_ms

    @pytest.mark.parametrize(
        ("route", "settings"),
        [(None, Settings()), (EU, _bedrock_settings()), (GATEWAY, _gateway_settings())],
        ids=["direct", "bedrock", "litellm"],
    )
    def test_every_route_blanks_the_sdk_bearer_token(
        self, spec: Callable[..., LaunchSpec], route: Any, settings: Settings
    ) -> None:
        assert _launch(spec(model=HAIKU, route=route, settings=settings)).env["ANTHROPIC_AUTH_TOKEN"] == ""

    def test_each_instance_has_its_own_home_and_keeps_it(self, spec: Callable[..., LaunchSpec]) -> None:
        first, second = FreehandHarness(), FreehandHarness()
        built = spec(model=HAIKU)

        def home_of(harness: FreehandHarness) -> str:
            launch = harness.launch(built)
            assert launch is not None
            return launch.env["FREEHAND_HOME"]

        assert home_of(first) != home_of(second)
        assert home_of(first) == home_of(first)


class TestTheLoginShellHome:
    """Freehand runs each ``bash`` call in a login shell, which resets PATH; the build's login-shell
    folder restores the mocks. The other login-shell cases are in ``tests/unit/env/test_home.py``."""

    def test_a_login_shell_home_sets_home_and_zdotdir_and_keeps_freehand_home(
        self, spec: Callable[..., LaunchSpec]
    ) -> None:
        env = dict(_launch(spec(model=HAIKU, login_shell_home="/scratch/login-shell")).env)
        assert env.get(HOME_VAR) == "/scratch/login-shell"
        assert env.get(ZDOTDIR_VAR) == "/scratch/login-shell"
        assert env["FREEHAND_HOME"] == FREEHAND_HOME

    def test_no_login_shell_home_leaves_home_alone(self, spec: Callable[..., LaunchSpec]) -> None:
        env = dict(_launch(spec(model=HAIKU)).env)
        assert HOME_VAR not in env
        assert ZDOTDIR_VAR not in env


class TestBedrock:
    def test_the_anthropic_endpoint_of_the_region_and_its_token(self, spec: Callable[..., LaunchSpec]) -> None:
        launch = _launch(spec(model=HAIKU, route=EU, settings=_bedrock_settings()))
        assert launch.argv == (
            "freehand",
            "-p",
            "-",
            "--json",
            "--provider=anthropic",
            "--model=eu.anthropic.claude-haiku-4-5-20251001-v1:0",
            "--api-base=https://bedrock-runtime.eu-north-1.amazonaws.com/anthropic",
            "--api-key-env=AWS_BEARER_TOKEN_BEDROCK",
        )
        assert launch.env["AWS_BEARER_TOKEN_BEDROCK"] == BEDROCK_TOKEN
        assert all(BEDROCK_TOKEN not in arg for arg in launch.argv)
        assert all(BEDROCK_TOKEN.encode() not in body for _, body in launch.config_files)

    def test_no_agent_model_is_the_route_model(self, spec: Callable[..., LaunchSpec]) -> None:
        argv = _argv(spec(route=EU, settings=_bedrock_settings()))
        assert _attached(argv, "--model") == EU.model

    def test_the_direct_route_sends_no_bedrock_token(self, spec: Callable[..., LaunchSpec]) -> None:
        assert "AWS_BEARER_TOKEN_BEDROCK" not in _launch(spec(model=HAIKU, settings=_bedrock_settings())).env


class TestTheGateway:
    @pytest.mark.parametrize(
        ("provider", "expected"),
        [
            (
                "anthropic",
                (
                    "freehand",
                    "-p",
                    "-",
                    "--json",
                    "--provider=anthropic",
                    "--model=deepseek.v3.2",
                    "--api-base=http://proxy:4000",
                    "--api-key-env=LITELLM_AUTH_TOKEN",
                ),
            ),
            (
                "openai",
                (
                    "freehand",
                    "-p",
                    "-",
                    "--json",
                    "--provider=openai-responses",
                    "--model=deepseek.v3.2",
                    "--api-base=http://proxy:4000/v1",
                    "--api-key-env=LITELLM_AUTH_TOKEN",
                ),
            ),
        ],
    )
    def test_the_proxy_endpoint_of_each_provider(
        self, spec: Callable[..., LaunchSpec], provider: str, expected: tuple[str, ...]
    ) -> None:
        built = spec(route=GATEWAY, settings=_gateway_settings(), harness_settings=AZURE_SETTINGS, provider=provider)
        launch = _launch(built)
        assert launch.argv == expected
        assert launch.env["LITELLM_AUTH_TOKEN"] == GATEWAY_TOKEN
        assert "AWS_BEARER_TOKEN_BEDROCK" not in launch.env
        assert all(GATEWAY_TOKEN not in arg for arg in launch.argv)

    def test_no_agent_model_is_the_route_model(self, spec: Callable[..., LaunchSpec]) -> None:
        assert _attached(_argv(spec(route=GATEWAY, settings=_gateway_settings())), "--model") == GATEWAY_MODEL


class TestTheEffectiveModel:
    @pytest.mark.parametrize(
        ("model", "route", "expected"),
        [
            (HAIKU, None, HAIKU),
            (HAIKU, BedrockRoute(region="us-east-1"), "us.anthropic.claude-haiku-4-5-20251001-v1:0"),
            ("us.anthropic.claude-x-v1:0", BedrockRoute(region="eu-north-1"), "us.anthropic.claude-x-v1:0"),
            (None, EU, EU.model),
            (None, GATEWAY, GATEWAY_MODEL),
            (HAIKU, GATEWAY, HAIKU),
            (None, None, None),
        ],
        ids=["direct", "bedrock", "bedrock-qualified", "bedrock-route", "litellm-route", "litellm", "none"],
    )
    def test_it_is_the_id_the_launch_sends(self, model: str | None, route: Any, expected: str | None) -> None:
        config = FreehandAgentConfig(type="freehand", model=model)
        assert FreehandHarness.effective_model(config, route, None) == expected

    def test_the_bedrock_id_is_the_argv_model(self, spec: Callable[..., LaunchSpec]) -> None:
        built = spec(model=HAIKU, route=EU, settings=_bedrock_settings())
        assert FreehandHarness.effective_model(built.config, EU, None) == _attached(_argv(built), "--model")


class TestTheKeyOrder:
    def test_the_openai_provider_puts_its_key_first(self) -> None:
        config = FreehandAgentConfig(type="freehand", provider="openai")
        contract = FreehandHarness.contract_for(config, Settings(), None)
        assert contract.credential_variables == ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")
        assert contract.model_copy(update={"credential_variables": CONTRACT.credential_variables}) == CONTRACT

    def test_the_anthropic_provider_keeps_the_class_order(self) -> None:
        config = FreehandAgentConfig(type="freehand")
        assert FreehandHarness.contract_for(config, Settings(), None) == CONTRACT
        assert CONTRACT.credential_variables == ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")

    def test_another_kinds_config_gets_the_class_contract(self) -> None:
        assert FreehandHarness.contract_for(BaseAgentConfig(type="other"), Settings(), None) == CONTRACT


class TestPreflight:
    @pytest.mark.parametrize(
        ("fields", "settings", "harness_settings", "problems"),
        [
            ({}, Settings(), None, [("agent.model", "freehand needs agent.model")]),
            (
                {"model": HAIKU, "provider": "openai"},
                Settings(api_backend=ApiBackend.BEDROCK),
                None,
                [("agent.provider", "not bedrock")],
            ),
            (
                {"model": HAIKU},
                Settings(api_backend=ApiBackend.LITELLM, litellm_base_url="http://u:p@h"),
                None,
                [(None, "LITELLM_BASE_URL carries a user name or password")],
            ),
            ({}, Settings(api_backend=ApiBackend.LITELLM, litellm_base_url="http://h:4000"), None, []),
            ({}, Settings(api_backend=ApiBackend.BEDROCK), None, []),
            ({"model": HAIKU}, Settings(), None, []),
            ({"model": HAIKU, "provider": "openai"}, Settings(), None, []),
            (
                {"model": HAIKU, "provider": "openai"},
                Settings(),
                PASSWORD_URL,
                [(None, "FREEHAND_OPENAI_BASE_URL carries a user name or password: put the key in OPENAI_API_KEY")],
            ),
            (
                {"model": HAIKU, "provider": "openai"},
                Settings(),
                FreehandSettings(freehand_openai_base_url=f"{AZURE}/responses"),
                [(None, API_PATH)],
            ),
            (
                {"model": HAIKU, "provider": "openai"},
                Settings(),
                FreehandSettings(freehand_openai_base_url=f"{AZURE}/responses/"),
                [(None, API_PATH)],
            ),
            ({"model": HAIKU, "provider": "openai"}, Settings(), AZURE_SETTINGS, []),
            (
                {"model": HAIKU, "provider": "openai"},
                Settings(),
                FreehandSettings(freehand_openai_base_url="https://h/v1/responses-archive"),
                [],
            ),
            ({"model": HAIKU}, Settings(), PASSWORD_URL, []),
            (
                {"model": HAIKU, "provider": "openai"},
                Settings(api_backend=ApiBackend.LITELLM, litellm_base_url="http://h:4000"),
                PASSWORD_URL,
                [],
            ),
            (
                {"provider": "openai"},
                Settings(),
                PASSWORD_URL,
                [("agent.model", "freehand needs agent.model"), (None, "FREEHAND_OPENAI_BASE_URL carries")],
            ),
        ],
        ids=[
            "direct-no-model",
            "openai-on-bedrock",
            "gateway-url-password",
            "gateway-no-model",
            "bedrock-no-model",
            "direct",
            "direct-openai",
            "openai-endpoint-password",
            "openai-endpoint-api-path",
            "openai-endpoint-api-path-slash",
            "openai-endpoint",
            "openai-endpoint-archive",
            "anthropic-ignores-endpoint",
            "gateway-ignores-endpoint",
            "endpoint-after-model",
        ],
    )
    def test_the_refusals(
        self,
        fields: dict[str, Any],
        settings: Settings,
        harness_settings: FreehandSettings | None,
        problems: list[tuple[str | None, str]],
    ) -> None:
        config = FreehandAgentConfig(type="freehand", **fields)
        found = FreehandHarness.preflight(config, settings, harness_settings)
        assert [problem.path for problem in found] == [path for path, _ in problems]
        assert all(words in problem.message for problem, (_, words) in zip(found, problems, strict=True))

    def test_the_gateway_url_is_not_repeated(self) -> None:
        settings = Settings(api_backend=ApiBackend.LITELLM, litellm_base_url="http://u:secretword@h")
        [problem] = FreehandHarness.preflight(FreehandAgentConfig(type="freehand", model=HAIKU), settings, None)
        assert "secretword" not in problem.message

    def test_the_openai_endpoint_is_not_repeated(self) -> None:
        config = FreehandAgentConfig(type="freehand", model=HAIKU, provider="openai")
        [problem] = FreehandHarness.preflight(config, Settings(), PASSWORD_URL)
        assert "secretword" not in problem.message

    def test_the_session_builds_the_freehand_settings(self) -> None:
        assert FreehandHarness.settings_model is FreehandSettings

    def test_another_kinds_config_is_not_checked(self) -> None:
        assert FreehandHarness.preflight(BaseAgentConfig(type="other"), Settings(), None) == []


class TestTheProbe:
    @pytest.mark.parametrize(("windows", "expected"), [(True, None), (False, "0.1.5")], ids=["windows", "posix"])
    async def test_a_windows_host_reports_no_version(
        self, monkeypatch: pytest.MonkeyPatch, windows: bool, expected: str | None
    ) -> None:
        """Freehand refuses native Windows, but its ``--version`` answers there
        (ADR 0025#freehand-docker-recommended)."""

        async def probe(self: CliHarness[Any], env: Environment, *, path_prepend: Sequence[str] = ()) -> str | None:
            del self, env, path_prepend
            return "0.1.5"

        monkeypatch.setattr(harness_module, "NATIVE_WINDOWS", windows)
        monkeypatch.setattr(CliHarness, "probe", probe)
        environment: Any = object()
        assert await FreehandHarness().probe(environment) == expected
