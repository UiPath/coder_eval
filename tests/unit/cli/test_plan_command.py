"""``coder-eval plan`` end to end, through the CLI runner."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from coder_eval.cli import app
from coder_eval.env import host
from coder_eval.kernel.errors import ERROR_TIPS
from coder_eval.schema.records.common import ErrorCategory
from tests.corpus import own_task_files
from tests.unit.cli.test_help_snapshot import surface
from tests.unit.resolve.conftest import REPO, plugin_root
from tools.workspace import released_kinds


runner = CliRunner()
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
REJECTIONS = Path(__file__).resolve().parents[1] / "resolve" / "fixtures" / "rejections"


def _out(result: object) -> str:
    return _ANSI.sub("", result.output)  # type: ignore[attr-defined]


def _write(tmp_path: Path, name: str, body: str) -> Path:
    task_file = tmp_path / name
    task_file.write_text(body, encoding="utf-8")
    return task_file


_MINIMAL = (
    "task_id: t\n"
    "description: x\n"
    "initial_prompt: do it\n"
    "agent:\n  type: claude-code\n"
    "sandbox:\n  driver: tempdir\n"
    "success_criteria:\n  - type: file_exists\n    path: f.txt\n    description: x\n"
)


class TestAnInlineCredential:
    def test_a_task_that_holds_a_token_is_refused_with_its_path(self, tmp_path: Path) -> None:
        inline = "sk-ant-" + "i" * 30
        task = _write(tmp_path, "t.yaml", _MINIMAL.replace("initial_prompt: do it", f"initial_prompt: use {inline}"))
        result = runner.invoke(app, ["plan", str(task)])
        assert result.exit_code == 1, _out(result)
        assert ".initial_prompt" in _out(result)
        assert "env_params, env_passthrough or build.secrets" in _out(result)
        assert inline not in _out(result)


class TestTheHappyPath:
    def test_one_task_exits_zero_and_prints_its_key(self) -> None:
        result = runner.invoke(app, ["plan", str(REPO / "tasks" / "hello_date.yaml")])
        assert result.exit_code == 0, _out(result)
        assert "default/hello_date_smoke_test/00" in _out(result)
        assert "1 replicate(s) planned" in _out(result)

    def test_the_corpus_resolves(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """`plan` over the live corpus (`tasks/`) exits 0."""
        monkeypatch.setattr(host, "POSIX", True)
        monkeypatch.chdir(REPO)
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        result = runner.invoke(app, ["plan", *map(str, own_task_files())])
        assert result.exit_code == 0, _out(result)
        assert "0 skipped, 0 error(s)" in _out(result)

    def test_the_corpus_plans_more_than_one_replicate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A directory that planned nothing would still exit 0; the count is the real gate."""
        monkeypatch.setattr(host, "POSIX", True)
        monkeypatch.chdir(REPO)
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        result = runner.invoke(app, ["plan", *map(str, own_task_files())])
        planned = int(_out(result).rsplit("\n", 2)[-2].split(" ", 1)[0])
        assert planned >= 50

    def test_without_the_plugin_path_the_corpus_plans(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No shipped task needs a variable the user must set: each plugin is an in-repo path."""
        monkeypatch.setattr(host, "POSIX", True)
        monkeypatch.chdir(REPO)
        monkeypatch.delenv("PLUGIN_PATH", raising=False)
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        result = runner.invoke(app, ["plan", "tasks/"])
        assert result.exit_code == 0, _out(result)
        assert "0 skipped, 0 error(s)" in _out(result)


class TestTheHarnessContractFlipsTheExitCode:
    def _plan(self, tmp_path: Path, agent_block: str) -> tuple[int, str]:
        body = _MINIMAL.replace("agent:\n  type: claude-code\n", agent_block)
        result = runner.invoke(app, ["plan", str(_write(tmp_path, "t.yaml", body)), "--strict"])
        return result.exit_code, _out(result)

    def test_an_unsupported_agent_field_flips_the_exit_code(self, tmp_path: Path) -> None:
        exit_code, printed = self._plan(tmp_path, "agent:\n  type: codex\n  permission_mode: acceptEdits\n")
        assert exit_code == 1
        assert "HarnessContractError" in printed
        assert "agent.permission_mode" in printed

    def test_an_undeclared_permission_value_flips_the_exit_code(self, tmp_path: Path) -> None:
        exit_code, printed = self._plan(tmp_path, "agent:\n  type: pi\n  permission_mode: acceptEdits\n")
        assert exit_code == 1
        assert "has no documented meaning" in printed

    def test_a_declared_permission_value_is_valid(self, tmp_path: Path) -> None:
        exit_code, printed = self._plan(tmp_path, "agent:\n  type: pi\n  permission_mode: plan\n")
        assert exit_code == 0, printed

    def test_the_refusal_names_the_layer_that_set_it(self, tmp_path: Path) -> None:
        _exit_code, printed = self._plan(tmp_path, "agent:\n  type: codex\n  permission_mode: acceptEdits\n")
        assert "(set by task)" in printed


class TestTheLenientDefault:
    def test_a_model_turn_limit_is_a_warning_by_default(self) -> None:
        result = runner.invoke(app, ["plan", str(REJECTIONS / "contract_max_turns_on_none.yaml")])
        assert result.exit_code == 0, _out(result)
        (warning,) = [line for line in _out(result).splitlines() if "ignored" in line]
        assert warning.startswith("  warning: run_limits.max_turns ignored (set by task): ")

    def test_an_unsupported_agent_field_is_a_warning_by_default(self) -> None:
        result = runner.invoke(app, ["plan", str(REJECTIONS / "contract_permission_mode_on_codex.yaml")])
        assert result.exit_code == 0, _out(result)
        warnings = [line for line in _out(result).splitlines() if "ignored" in line]
        assert len(warnings) == 1
        assert warnings[0].startswith("  warning: agent.permission_mode ignored (set by task): ")


class TestTheLegacyKeys:
    def test_a_legacy_key_is_a_warning_by_default(self, tmp_path: Path) -> None:
        result = runner.invoke(app, ["plan", str(_write(tmp_path, "t.yaml", _MINIMAL + "max_iterations: 2\n"))])
        assert result.exit_code == 0, _out(result)
        assert "  warning: max_iterations ignored (set by task): " in _out(result)

    def test_strict_refuses_a_legacy_key(self, tmp_path: Path) -> None:
        task_file = _write(tmp_path, "t.yaml", _MINIMAL + "max_iterations: 2\n")
        result = runner.invoke(app, ["plan", str(task_file), "--strict"])
        assert result.exit_code == 1
        assert "TaskDefinitionError" in _out(result)
        assert "max_iterations" in _out(result)


class TestArgumentsAndDiscovery:
    def test_an_unmatched_pattern_exits_one_naming_it(self, tmp_path: Path) -> None:
        result = runner.invoke(app, ["plan", str(tmp_path / "nothing-here-*.yaml")])
        assert result.exit_code == 1
        assert "no match" in _out(result)

    def test_an_experiment_that_does_not_load_exits_one(self, tmp_path: Path) -> None:
        result = runner.invoke(
            app, ["plan", str(REPO / "tasks" / "hello_date.yaml"), "-e", str(tmp_path / "absent.yaml")]
        )
        assert result.exit_code == 1
        assert "Failed to load experiment" in _out(result)

    def test_a_malformed_experiment_exits_one(self, tmp_path: Path) -> None:
        exp = _write(tmp_path, "bad.yaml", "experiment_id: 123\nvariants: not-a-list\n")
        result = runner.invoke(app, ["plan", str(REPO / "tasks" / "hello_date.yaml"), "-e", str(exp)])
        assert result.exit_code == 1
        assert "Failed to load experiment" in _out(result)

    def test_a_directory_expands_to_the_yaml_under_it(self, tmp_path: Path) -> None:
        _write(tmp_path, "one.yaml", _MINIMAL)
        _write(tmp_path, "two.yaml", _MINIMAL.replace("task_id: t", "task_id: u"))
        result = runner.invoke(app, ["plan", str(tmp_path)])
        assert result.exit_code == 0, _out(result)
        assert "2 replicate(s) planned" in _out(result)

    def test_an_empty_directory_exits_one(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        result = runner.invoke(app, ["plan", str(empty)])
        assert result.exit_code == 1
        assert "no match" in _out(result)


class TestHelp:
    def test_the_argument_is_still_task_files(self) -> None:
        result = runner.invoke(app, ["plan", "--help"])
        assert "task_files" in _out(result).lower()

    def test_every_option_the_task_invalid_tip_names_is_a_plan_option(self) -> None:
        named = re.findall(r"(?<![\w-])--?[A-Za-z][\w-]*", ERROR_TIPS[ErrorCategory.TASK_INVALID])
        assert named
        assert set(named) <= set(surface()["plan"]["options"])


def _rejection_fixtures() -> list[Path]:
    return [p for p in sorted(REJECTIONS.glob("*.yaml")) if not p.name.startswith("dataset_")]


@pytest.mark.parametrize("task_file", _rejection_fixtures(), ids=lambda p: p.stem)
def test_every_rejection_fixture_exits_one_naming_its_class(
    task_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("EMPTY_PLUGIN", str(empty))
    declared = task_file.read_text(encoding="utf-8").splitlines()[0].removeprefix("# rejects: ").split(" ")[0]
    result = runner.invoke(app, ["plan", str(task_file), "--strict"])
    assert result.exit_code == 1, _out(result)
    assert declared in _out(result)


class TestNoSecretReachesTheOutput:
    """`plan` prints, logs and persists its messages."""

    _SECRET = "sk-ant-TOPSECRET"  # noqa: S105 — the fake value these tests prove never escapes

    def _plan_template(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str) -> Result:
        for name in ("FAKE_SECRET_KEY", "ANTHROPIC_API_KEY", "MY_AUTH_TOKEN"):
            monkeypatch.setenv(name, self._SECRET)
        body = _MINIMAL.replace(
            "sandbox:\n  driver: tempdir\n",
            f"sandbox:\n  driver: tempdir\n  template_sources:\n    - type: template_dir\n      path: {path}\n",
        )
        return runner.invoke(app, ["plan", str(_write(tmp_path, "leak.yaml", body))])

    def test_a_credential_named_plugin_root_never_reaches_stdout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`_plugin_lines` joins the resolved roots UNTRUNCATED, so this sink shows the whole value.

        The template sink cannot sense it: `render._one_line` clips every value at 100 characters,
        and a `tmp_path` prefix alone eats the window.
        """
        root = plugin_root(tmp_path / self._SECRET, "probe")
        monkeypatch.setenv("MY_PLUGIN_KEY", str(root))
        body = _MINIMAL.replace(
            "agent:\n  type: claude-code\n",
            "agent:\n  type: claude-code\n  plugins:\n    - type: local\n      path: $MY_PLUGIN_KEY\n",
        )
        result = runner.invoke(app, ["plan", str(_write(tmp_path, "plug.yaml", body))])
        output = _out(result)
        assert result.exit_code == 1, output
        assert self._SECRET not in output
        assert "withheld from task resolution deliberately" in output

    @pytest.mark.parametrize(
        "path",
        ["$FAKE_SECRET_KEY/tpl", "$ANTHROPIC_API_KEY/tpl", "$MY_AUTH_TOKEN/tpl"],
        ids=["suffix-rule", "settings-marker", "token-suffix"],
    )
    def test_a_credential_named_variable_does_not_resolve(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
    ) -> None:
        result = self._plan_template(tmp_path, monkeypatch, path)
        output = _out(result)
        assert result.exit_code == 1, output
        assert self._SECRET not in output
        assert "withheld from task resolution deliberately" in output

    def test_an_ordinary_variable_still_resolves(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The filter is a denylist over names, not a refusal of expansion."""
        template = tmp_path / "tpl"
        template.mkdir()
        monkeypatch.setenv("MY_TEMPLATE_DIR", str(template))
        assert "1 replicate(s) planned" in _out(self._plan_template(tmp_path, monkeypatch, "$MY_TEMPLATE_DIR"))


def test_plan_exits_one_for_an_invalid_task_definition(tmp_path: Path) -> None:
    """The exit code end to end: a definition the run cannot honour is a refusal, not a skip."""
    task = _write(tmp_path, "typo.yaml", _MINIMAL + "agnet:\n  type: claude-code\n")
    result = runner.invoke(app, ["plan", str(task)])
    assert result.exit_code == 1, _out(result)
    assert "TaskDefinitionError" in _out(result)
    assert "nothing was planned" in _out(result)


def test_the_dataset_fixture_is_refused() -> None:
    """A dataset that cannot be expanded is a refusal, like any file the loader cannot read."""
    result = runner.invoke(app, ["plan", str(REJECTIONS / "dataset_duplicate_row_ids.yaml")])
    assert result.exit_code == 1, _out(result)
    assert "1 error(s) in 1 task file(s)" in _out(result)


def test_a_yaml_syntax_error_is_refused_once(tmp_path: Path) -> None:
    task = _write(tmp_path, "bad.yaml", "task_id: x\n  bad: [\n")
    result = runner.invoke(app, ["plan", str(task)])
    output = _out(result)
    assert result.exit_code == 1, output
    assert output.count("ScannerError") == 1, output
    assert "skipped:" not in output


def test_a_bad_file_does_not_hide_the_others(tmp_path: Path) -> None:
    broken = _write(tmp_path, "broken.yaml", "task_id: x\n  bad: [\n")
    typo = _write(tmp_path, "typo.yaml", _MINIMAL + "agnet:\n  type: claude-code\n")
    output = _out(runner.invoke(app, ["plan", str(broken), str(typo)]))
    assert "ScannerError" in output
    assert "TaskDefinitionError" in output
    assert "plan refused: 2 error(s) in 2 task file(s); nothing was planned" in output


def test_the_root_callback_loads_the_harnesses_before_the_command_runs() -> None:
    """`plan` resolves an ``agent:`` block only because the callback installed the kinds."""
    from coder_eval.harness.registry import _reset_for_tests, load_harnesses, registry
    from coder_eval.schema.inputs.agent_config import _reset_kind_configs, kind_configs

    try:
        _reset_for_tests()
        _reset_kind_configs()
        assert kind_configs() == {}
        result = runner.invoke(app, ["plan", str(REPO / "tasks" / "pi_smoke_test.yaml")])
        assert result.exit_code == 0, _out(result)
        assert sorted(released_kinds(registry())) == [
            "antigravity",
            "claude-code",
            "codex",
            "delegate",
            "freehand",
            "grok-build",
            "none",
            "opencode",
            "pi",
        ]
    finally:
        _reset_for_tests()
        _reset_kind_configs()
        load_harnesses()


@pytest.mark.parametrize("command", ["plan", "run"])
def test_a_refused_task_file_prints_its_error_once(command: str, tmp_path: Path) -> None:
    """`run` refuses at plan, before any spend."""
    task = _write(tmp_path, "typo.yaml", _MINIMAL + "task_idd: t\n")
    result = runner.invoke(app, [command, str(task)])
    assert result.exit_code == 1, _out(result)
    assert _out(result).count("Extra inputs are not permitted") == 1


class TestTheStreams:
    """`plan` prints a refusal on stdout, as it prints a plan, and an experiment that does not load on stderr."""

    def test_a_refusal_is_on_stdout(self, tmp_path: Path) -> None:
        task_file = _write(tmp_path, "t.yaml", _MINIMAL + "max_iterations: 2\n")
        result = runner.invoke(app, ["plan", str(task_file), "--strict"])
        assert result.exit_code == 1
        assert "TaskDefinitionError" in result.stdout
        assert "TaskDefinitionError" not in result.stderr

    def test_an_experiment_that_does_not_load_is_on_stderr(self, tmp_path: Path) -> None:
        result = runner.invoke(
            app, ["plan", str(REPO / "tasks" / "hello_date.yaml"), "-e", str(tmp_path / "absent.yaml")]
        )
        assert result.exit_code == 1
        assert result.stderr.startswith("Failed to load experiment")
        assert result.stdout == ""


class TestTheOverrideOptions:
    HELLO = str(REPO / "tasks" / "hello_date.yaml")

    def test_an_unknown_override_path_exits_2(self) -> None:
        result = runner.invoke(app, ["plan", self.HELLO, "-D", "nonesuch.x=1"], env={"COLUMNS": "200"})
        assert result.exit_code == 2, _out(result)
        assert "unknown override root 'nonesuch'" in _out(result)

    def test_a_bad_override_value_refuses_the_task_file(self) -> None:
        result = runner.invoke(app, ["plan", self.HELLO, "-D", "run_limits.max_tool_calls=abc"])
        assert result.exit_code == 1, _out(result)
        assert "OverrideError: -D run_limits.max_tool_calls" in _out(result)
        assert "plan refused" in _out(result)

    def test_type_sets_the_kind(self) -> None:
        result = runner.invoke(app, ["plan", self.HELLO, "--type", "codex"])
        assert "agent.type = codex [cli: --type]" in _out(result), _out(result)

    def test_dash_d_agent_type_beats_type(self) -> None:
        result = runner.invoke(app, ["plan", self.HELLO, "--type", "codex", "-D", "agent.type=claude-code"])
        assert "agent.type = claude-code [cli: -D agent.type]" in _out(result), _out(result)

    def test_model_sets_the_model(self) -> None:
        result = runner.invoke(app, ["plan", self.HELLO, "-m", "claude-haiku-4-5-20251001"])
        assert "agent.model = claude-haiku-4-5-20251001 [cli: -D agent.model]" in _out(result), _out(result)

    def test_repeats_plans_three_replicates(self) -> None:
        result = runner.invoke(app, ["plan", self.HELLO, "--repeats", "3"])
        assert "3 replicate(s) planned" in _out(result), _out(result)
        assert "default/hello_date_smoke_test/02" in _out(result)

    def test_driver_sets_the_driver(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(host, "POSIX", True)
        result = runner.invoke(app, ["plan", self.HELLO, "--driver", "docker"])
        assert "sandbox.driver = docker [cli: -D sandbox.driver]" in _out(result), _out(result)

    def test_backend_reaches_the_routes(self) -> None:
        result = runner.invoke(app, ["plan", self.HELLO, "--backend", "bedrock"])
        assert "Bedrock routing is enabled but missing required settings" in _out(result), _out(result)
