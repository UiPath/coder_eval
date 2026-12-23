"""``reports.harbor.packager`` and ``write``: one resolved task entry as a Harbor task tree.

Each case writes a task YAML, compiles it with `compile_tasks` (the path ``coder-eval export``
takes), renders it and, where a case reads files, writes the tree into ``tmp_path``.

The install layer puts coder-eval into any image, and the working directory is a rule
(arch#harbor). The task's credentials and skills both export.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
import yaml
from pydantic import AliasChoices, Field

from coder_eval.pipeline.compile import PlanRefusedError, compile_tasks
from coder_eval.reports.harbor import packager
from coder_eval.reports.harbor.packager import (
    CriteriaNotExportableError,
    ExportTree,
    TaskNotExportableError,
    render_export,
)
from coder_eval.reports.harbor.paths import FORWARDED_SETTINGS, UV_IMAGE
from coder_eval.reports.harbor.write import UnsafeExportPathError, write_tree
from coder_eval.schema.inputs.container_paths import AGENT_TASK_DIR, AGENT_TASK_YAML
from coder_eval.schema.inputs.criteria import FileExistsCriterion, UiPathEvalCriterion
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.settings import HarnessSettings, Settings, load_settings
from tests.unit.reports.harbor.conftest import export_options


VERSION = "1.2.3"
HAIKU = "claude-haiku-4-5-20251001"
AGENT_TASK = Path("environment/coder-eval-task") / PurePosixPath(AGENT_TASK_YAML).name

UIPATH_EVAL = [{"type": "uipath_eval", "agent_name": "a", "eval_set": "e.json", "thresholds": {}, "description": "d"}]
BASE_TASK: dict[str, object] = {
    "task_id": "greet",
    "description": "Write a greeting to greeting.txt.",
    "tags": ["smoke"],
    "agent": {"type": "claude-code"},
    "initial_prompt": "Write 'hello' to greeting.txt.",
    "sandbox": {
        "driver": "docker",
        "docker": {"image": "byod-custom-image:0.1.0", "network": "none"},
        "limits": {"max_memory_mb": 2048, "max_cpus": 2},
    },
    "success_criteria": [
        {"type": "file_exists", "path": "greeting.txt", "description": "exists"},
        {"type": "file_contains", "path": "greeting.txt", "includes": ["hello"], "description": "content"},
    ],
}


def write_task(tmp_path: Path, overrides: Mapping[str, object] | None = None) -> Path:
    task_file = tmp_path / "task.yaml"
    task_file.write_text(yaml.safe_dump({**BASE_TASK, **(overrides or {})}, sort_keys=False), encoding="utf-8")
    return task_file


def render(
    tmp_path: Path,
    overrides: Mapping[str, object] | None = None,
    *,
    version: str = VERSION,
    environ: Mapping[str, str] | None = None,
) -> ExportTree:
    environ = dict(environ or {})
    plan = compile_tasks(
        [write_task(tmp_path, overrides)],
        experiment=None,
        options=export_options(environ),
        settings=Settings(runs_dir=tmp_path / "runs"),
    )
    (entry,) = plan.tasks
    return render_export(entry, version=version, environ=environ)


def export(tmp_path: Path, overrides: Mapping[str, object] | None = None, **options: Any) -> tuple[ExportTree, Path]:
    tree = render(tmp_path, overrides, **options)
    out = tmp_path / "out"
    write_tree(tree, out)
    return tree, out


def passthrough(name: str) -> str:
    """How ``task.toml`` forwards a variable: its name, never its value, and never required."""
    return f"${{{name}:-}}"


def read_yaml(out: Path, rel: Path | str) -> dict[str, Any]:
    return yaml.safe_load((out / rel).read_text(encoding="utf-8"))


def read_toml(out: Path) -> dict[str, Any]:
    return tomllib.loads((out / "task.toml").read_text(encoding="utf-8"))


def dockerfile(out: Path) -> str:
    return (out / "environment" / "Dockerfile").read_text(encoding="utf-8")


def docker_task(tmp_path: Path, dockerfile_text: str, **docker: object) -> dict[str, object]:
    env_dir = tmp_path / "environment"
    env_dir.mkdir()
    (env_dir / "Dockerfile").write_text(dockerfile_text, encoding="utf-8")
    return {"sandbox": {"driver": "docker", "docker": {"dockerfile_path": "environment/Dockerfile", **docker}}}


class TestStructuralRefusals:
    def test_tempdir_driver_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(TaskNotExportableError, match="driver"):
            render(tmp_path, {"sandbox": {"driver": "tempdir"}})

    def test_unsupported_criteria_are_refused_before_any_file_is_written(self, tmp_path: Path) -> None:
        criteria = [{"type": "cli_called", "verb": "v", "tool": "uip", "description": "d"}]
        sandbox = {**BASE_TASK["sandbox"], "record_cli": [{"tool": "uip"}]}
        with pytest.raises(CriteriaNotExportableError, match=r"Remove them\.$"):
            export(tmp_path, {"success_criteria": criteria, "sandbox": sandbox})
        assert not (tmp_path / "out").exists(), "a refused export must not leave a partial directory behind"

    def test_credential_criteria_export(self, tmp_path: Path) -> None:
        criteria = [{"type": "llm_judge", "prompt": "grade it", "description": "d"}]
        _, out = export(tmp_path, {"success_criteria": criteria})
        assert f'"coder-eval=={VERSION}"' in dockerfile(out)

    def test_a_skills_task_exports(self, tmp_path: Path) -> None:
        criteria = [{"type": "skill_triggered", "expected_skill": "s", "skill_name": "s", "description": "d"}]
        assert render(tmp_path, {"success_criteria": criteria}).files


class TestEmittedDirectoryStructure:
    def test_full_export_produces_the_documented_layout(self, tmp_path: Path) -> None:
        _, out = export(tmp_path)
        for rel in ("task.toml", "instruction.md", "environment/Dockerfile", "tests/test.sh", "tests/task.yaml"):
            assert (out / rel).is_file(), rel
        assert (out / AGENT_TASK).is_file()
        assert (out / "environment" / "coder-eval-task" / "experiment.yaml").is_file()

    def test_instruction_md_is_a_fixed_placeholder_not_the_real_prompt(self, tmp_path: Path) -> None:
        _, out = export(tmp_path)
        text = (out / "instruction.md").read_text(encoding="utf-8")
        assert "greeting.txt" not in text
        assert "generated" in text.lower()
        assert "environment/coder-eval-task/task.yaml" in text
        assert "coder_eval_harbor.agent:CoderEvalAgent" in text
        assert read_yaml(out, AGENT_TASK)["initial_prompt"] == "Write 'hello' to greeting.txt."

    def test_test_sh_is_executable(self, tmp_path: Path) -> None:
        """What the script says is the golden's (``test_export_golden.py``); what it does is ``test_test_sh.py``'s."""
        _, out = export(tmp_path)
        if os.name != "nt":
            assert (out / "tests" / "test.sh").stat().st_mode & 0o111, "test.sh must be executable"

    def test_task_toml_parses_and_carries_the_mapped_fields(self, tmp_path: Path) -> None:
        _, out = export(tmp_path)
        doc = read_toml(out)
        assert doc["task"]["name"] == "coder-eval/greet"
        assert doc["task"]["keywords"] == ["smoke"]
        assert "docker_image" not in doc["environment"]
        assert "workdir" not in doc["environment"]
        assert doc["environment"]["memory_mb"] == 2048
        assert doc["environment"]["cpus"] == 2
        assert doc["environment"]["network_mode"] == "no-network"

    def test_network_bridge_maps_to_public(self, tmp_path: Path) -> None:
        _, out = export(tmp_path, {"sandbox": {"driver": "docker", "docker": {"network": "bridge"}}})
        assert read_toml(out)["environment"]["network_mode"] == "public"


class TestVerifierTaskYaml:
    def test_never_sets_agent_type_none(self, tmp_path: Path) -> None:
        """The verifier keeps the task's own agent block; a placeholder kind would name a harness in `src/`."""
        _, out = export(tmp_path, {"agent": {"type": "claude-code", "model": HAIKU}})
        agent = read_yaml(out, "tests/task.yaml")["agent"]
        assert agent["type"] == "claude-code"
        assert agent["model"] == HAIKU

    @pytest.mark.parametrize("kind", ["pi", "codex"])
    def test_reloaded_agent_config_passes_the_harness_contract(self, tmp_path: Path, kind: str) -> None:
        """The agent phase re-runs the contract check on this file: a model default must not look set."""
        _, out = export(tmp_path, {"agent": {"type": kind}})
        assert "permission_mode" not in read_yaml(out, AGENT_TASK)["agent"]
        plan = compile_tasks(
            [out / AGENT_TASK],
            experiment=out / "environment" / "coder-eval-task" / "experiment.yaml",
            options=export_options(),
            settings=Settings(runs_dir=tmp_path / "runs"),
        )
        assert plan.tasks[0].task is not None

    def test_reloads_as_a_valid_task_definition(self, tmp_path: Path) -> None:
        reloaded = TaskDefinition.model_validate(read_yaml(export(tmp_path)[1], "tests/task.yaml"))
        assert reloaded.task_id == "greet"
        assert len(reloaded.success_criteria) == 2

    def test_reference_comparison_survives_the_none_agent_trap(self, tmp_path: Path) -> None:
        (tmp_path / "reference").mkdir()
        (tmp_path / "reference" / "greeting.txt").write_text("hello", encoding="utf-8")
        criteria = [
            {
                "type": "reference_comparison",
                "agent_file": "greeting.txt",
                "reference_file": "greeting.txt",
                "description": "r",
            }
        ]
        _, out = export(tmp_path, {"reference": {"directory": "reference"}, "success_criteria": criteria})
        reloaded = TaskDefinition.model_validate(read_yaml(out, "tests/task.yaml"))
        assert reloaded.reference is not None
        assert reloaded.reference.directory == "reference"
        assert (out / "tests" / "reference" / "greeting.txt").read_text(encoding="utf-8") == "hello"


class TestAgentPhaseTaskYaml:
    def test_baked_at_fixed_path_via_dockerfile_copy(self, tmp_path: Path) -> None:
        _, out = export(tmp_path, docker_task(tmp_path, "FROM ubuntu:24.04\nWORKDIR /app\n"))
        assert (out / AGENT_TASK).exists()
        assert f"COPY coder-eval-task/ {AGENT_TASK_DIR}/" in dockerfile(out)
        assert not (out / "environment" / "docker-compose.yaml").exists()

    def test_carries_the_real_agent_config_but_no_real_criteria(self, tmp_path: Path) -> None:
        _, out = export(tmp_path, {"agent": {"type": "claude-code", "model": HAIKU}})
        emitted = read_yaml(out, AGENT_TASK)
        assert emitted["agent"]["type"] == "claude-code"
        assert emitted["agent"]["model"] == HAIKU
        assert emitted["success_criteria"] == []

    def test_sandbox_driver_forced_to_tempdir_no_nested_docker(self, tmp_path: Path) -> None:
        sandbox = read_yaml(export(tmp_path)[1], AGENT_TASK)["sandbox"]
        assert sandbox["driver"] == "tempdir"
        assert "docker" not in sandbox

    def test_reloads_as_a_valid_task_definition(self, tmp_path: Path) -> None:
        assert TaskDefinition.model_validate(read_yaml(export(tmp_path)[1], AGENT_TASK)).task_id == "greet"

    def test_prebuilt_image_gets_a_from_line_and_the_install_layer(self, tmp_path: Path) -> None:
        _, out = export(tmp_path)
        text = dockerfile(out)
        assert text.startswith("FROM byod-custom-image:0.1.0\nWORKDIR /work\n")
        assert f"COPY --from={UV_IMAGE} /uv /usr/local/bin/uv" in text
        assert "docker_image" not in read_toml(out)["environment"]
        assert not (out / "environment" / "docker-compose.yaml").exists()


class TestDockerfileWorkdirResolution:
    def test_an_unset_working_dir_gives_workdir_work(self, tmp_path: Path) -> None:
        tree, out = export(tmp_path, docker_task(tmp_path, "FROM ubuntu:24.04\nRUN apt-get update\n"))
        assert "FROM ubuntu:24.04\nRUN apt-get update\nWORKDIR /work\n" in dockerfile(out)
        assert not any("WORKDIR" in warning for warning in tree.warnings)

    def test_auto_working_dir_writes_no_workdir_line_and_warns(self, tmp_path: Path) -> None:
        original = "FROM ubuntu:24.04\nWORKDIR /workspace\nRUN apt-get update\n"
        tree, out = export(tmp_path, docker_task(tmp_path, original, working_dir="auto"))
        text = dockerfile(out)
        assert text.startswith(original)
        assert text.count("WORKDIR") == 1
        assert any("'auto'" in warning for warning in tree.warnings)

    def test_docker_working_dir_override_wins_over_the_dockerfile(self, tmp_path: Path) -> None:
        _, out = export(
            tmp_path, docker_task(tmp_path, "FROM ubuntu:24.04\nWORKDIR /workspace\n", working_dir="/custom")
        )
        assert "WORKDIR /workspace\nWORKDIR /custom\n" in dockerfile(out)


class TestPrePostRun:
    def test_pre_run_is_translated_into_the_agent_phase_task_yaml(self, tmp_path: Path) -> None:
        tree, out = export(tmp_path, {"pre_run": [{"command": "echo setup", "timeout": 15}]})
        assert not any("pre_run" in warning for warning in tree.warnings)
        commands = [step["command"] for step in read_yaml(out, AGENT_TASK)["pre_run"]]
        assert commands.count("echo setup") == 1
        assert "pre_run" not in read_yaml(out, "tests/task.yaml")

    def test_post_run_is_kept_once_without_a_warning(self, tmp_path: Path) -> None:
        tree, out = export(tmp_path, {"post_run": [{"command": "echo cleanup"}]})
        assert not any("post_run" in warning for warning in tree.warnings)
        commands = [step["command"] for step in read_yaml(out, AGENT_TASK)["post_run"]]
        assert commands.count("echo cleanup") == 1
        assert "post_run" not in read_yaml(out, "tests/task.yaml")

    def test_no_pre_or_post_run_produces_no_such_warnings(self, tmp_path: Path) -> None:
        assert not any("pre_run" in w or "post_run" in w for w in render(tmp_path).warnings)


class TestEnvPassthroughSections:
    def test_default_env_passthrough_names_land_in_both_sections_as_templates(self, tmp_path: Path) -> None:
        doc = read_toml(export(tmp_path)[1])
        assert doc["environment"]["env"]["ANTHROPIC_API_KEY"] == passthrough("ANTHROPIC_API_KEY")
        assert doc["environment"]["env"]["AWS_BEARER_TOKEN_BEDROCK"] == passthrough("AWS_BEARER_TOKEN_BEDROCK")
        assert doc["verifier"]["env"]["ANTHROPIC_API_KEY"] == passthrough("ANTHROPIC_API_KEY")

    def test_a_user_home_is_never_forwarded(self, tmp_path: Path) -> None:
        overrides = {"sandbox": {"driver": "docker", "docker": {"env_passthrough_extra": ["HOME"]}}}
        doc = read_toml(export(tmp_path, overrides)[1])
        assert "HOME" not in doc["environment"]["env"]
        assert "HOME" not in doc["verifier"]["env"]

    def test_env_passthrough_extra_is_included_too(self, tmp_path: Path) -> None:
        overrides = {"sandbox": {"driver": "docker", "docker": {"env_passthrough_extra": ["MY_CUSTOM_TOKEN"]}}}
        assert read_toml(export(tmp_path, overrides)[1])["environment"]["env"]["MY_CUSTOM_TOKEN"] == passthrough(
            "MY_CUSTOM_TOKEN"
        )

    def test_the_agent_kinds_own_settings_are_forwarded_in_both_sections(self, tmp_path: Path) -> None:
        """coder-eval runs in the Harbor container and reads the kind's key there, not the default allowlist."""
        overrides = {"agent": {"type": "codex"}, "sandbox": {"driver": "docker", "docker": {"env_passthrough": []}}}
        doc = read_toml(export(tmp_path, overrides)[1])
        for section in (doc["environment"]["env"], doc["verifier"]["env"]):
            assert section["CODEX_API_KEY"] == passthrough("CODEX_API_KEY")
            assert section["CODEX_API_VERSION"] == passthrough("CODEX_API_VERSION")

    def test_an_aliased_settings_field_forwards_the_names_its_alias_reads(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Aliased(HarnessSettings):
            token: str | None = Field(default=None, validation_alias=AliasChoices("VENDOR_KEY", "VENDOR_TOKEN"))

        monkeypatch.setattr(packager, "settings_models", lambda: {"codex": Aliased})
        overrides = {"agent": {"type": "codex"}, "sandbox": {"driver": "docker", "docker": {"env_passthrough": []}}}
        section = read_toml(export(tmp_path, overrides)[1])["environment"]["env"]
        assert {"VENDOR_KEY", "VENDOR_TOKEN"} <= set(section)
        assert "TOKEN" not in section

    def test_env_section_holds_only_the_forwarded_settings_when_the_allowlist_is_empty(self, tmp_path: Path) -> None:
        """The core forwarded settings and the claude-code kind's own ``IS_SANDBOX`` and ``CLAUDE_CODE_BUBBLEWRAP``."""
        doc = read_toml(export(tmp_path, {"sandbox": {"driver": "docker", "docker": {"env_passthrough": []}}})[1])
        forwarded = {name: f"${{{name}:-}}" for name in (*FORWARDED_SETTINGS, "IS_SANDBOX", "CLAUDE_CODE_BUBBLEWRAP")}
        assert doc["environment"]["env"] == forwarded
        assert doc["verifier"]["env"] == forwarded


class TestTemplateSourcesCopy:
    def write_template_dir(self, tmp_path: Path) -> Path:
        template_dir = tmp_path / "starter"
        template_dir.mkdir()
        (template_dir / "main.py").write_text("def stub(): ...\n", encoding="utf-8")
        return template_dir

    def with_sources(self, *sources: dict[str, object]) -> dict[str, object]:
        docker = {"image": "byod-custom-image:0.1.0", "network": "none"}
        return {"sandbox": {"driver": "docker", "docker": docker, "template_sources": list(sources)}}

    def test_template_dir_is_copied_into_the_task_context(self, tmp_path: Path) -> None:
        template_dir = self.write_template_dir(tmp_path)
        (template_dir / "linked.py").symlink_to(template_dir / "main.py")
        _, out = export(tmp_path, self.with_sources({"type": "template_dir", "path": str(template_dir)}))
        copied = out / "environment" / "coder-eval-task" / "templates" / "0"
        assert (copied / "main.py").read_text(encoding="utf-8") == "def stub(): ...\n"
        assert not (copied / "linked.py").exists(), "a symlink is not copied"
        emitted = read_yaml(out, AGENT_TASK)["sandbox"]["template_sources"]
        assert emitted == [{"type": "template_dir", "path": f"{AGENT_TASK_DIR}/templates/0"}]

    def test_agent_phase_sandbox_preserves_python_and_limits(self, tmp_path: Path) -> None:
        overrides = {
            "sandbox": {
                "driver": "docker",
                "docker": {"image": "byod-custom-image:0.1.0", "network": "none"},
                "python": {"env_packages": ["pytest"]},
                "limits": {"max_memory_mb": 512},
            }
        }
        sandbox = read_yaml(export(tmp_path, overrides)[1], AGENT_TASK)["sandbox"]
        assert sandbox["driver"] == "tempdir"
        assert sandbox["python"]["env_packages"] == ["pytest"]
        assert sandbox["limits"]["max_memory_mb"] == 512
        assert "docker" not in sandbox

    def test_no_templates_dir_when_the_task_has_no_template_sources(self, tmp_path: Path) -> None:
        tree, out = export(tmp_path)
        assert not (out / "environment" / "coder-eval-task" / "templates").exists()
        assert not (out / "environment" / "docker-compose.yaml").exists()
        assert not tree.copies

    def test_nonexistent_template_dir_is_a_hard_export_failure(self, tmp_path: Path) -> None:
        missing = tmp_path / "does-not-exist"
        with pytest.raises(TaskNotExportableError, match="is not a directory"):
            export(tmp_path, self.with_sources({"type": "template_dir", "path": str(missing)}))
        assert not (tmp_path / "out").exists()

    def test_non_template_dir_source_is_carried_over_unchanged_with_a_warning(self, tmp_path: Path) -> None:
        starter = {"type": "starter_files", "files": [{"path": "README.md", "content": "hello"}]}
        tree, out = export(tmp_path, self.with_sources(starter))
        assert any("StarterFilesSource" in w and "not a directory source" in w for w in tree.warnings)
        (emitted,) = read_yaml(out, AGENT_TASK)["sandbox"]["template_sources"]
        assert emitted["files"] == [{"path": "README.md", "content": "hello"}]


class TestNew:
    def test_the_install_layer_pins_the_running_version(self, tmp_path: Path) -> None:
        text = dockerfile(export(tmp_path, version="9.8.7")[1])
        assert '"coder-eval==9.8.7"' in text
        assert text.rstrip().endswith(f"COPY coder-eval-task/ {AGENT_TASK_DIR}/")

    def test_the_install_layer_downloads_its_own_interpreter(self, tmp_path: Path) -> None:
        """`FROM coder-eval-agent` sets `UV_PYTHON_DOWNLOADS=never` and puts the task's Python on PATH."""
        text = dockerfile(export(tmp_path)[1])
        run = text[text.index("RUN UV_TOOL_DIR") : text.index("uv tool install")]
        assert "UV_PYTHON_DOWNLOADS=automatic" in run
        assert "UV_PYTHON_PREFERENCE=only-managed" in run

    def test_uipath_eval_adds_the_extra(self, tmp_path: Path) -> None:
        _, out = export(tmp_path, {"success_criteria": UIPATH_EVAL})
        assert f'"coder-eval[uipath]=={VERSION}"' in dockerfile(out)

    def test_the_extra_comes_from_the_criterion_model(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(UiPathEvalCriterion, "extra", "other")
        _, out = export(tmp_path, {"success_criteria": UIPATH_EVAL})
        assert f'"coder-eval[other]=={VERSION}"' in dockerfile(out)

    def test_several_extras_are_sorted_and_named_once(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(UiPathEvalCriterion, "extra", "zeta")
        monkeypatch.setattr(FileExistsCriterion, "extra", "alpha")
        exists = {"type": "file_exists", "path": "a", "description": "d"}
        _, out = export(tmp_path, {"success_criteria": [*UIPATH_EVAL, exists, exists]})
        assert f'"coder-eval[alpha,zeta]=={VERSION}"' in dockerfile(out)

    def test_the_kind_and_criterion_extras_merge_sorted(self, tmp_path: Path) -> None:
        _, out = export(tmp_path, {"agent": {"type": "codex"}, "success_criteria": UIPATH_EVAL})
        assert f'"coder-eval[codex,uipath]=={VERSION}"' in dockerfile(out)

    def test_the_kind_extra_comes_from_the_metadata(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(packager, "kind_extra", lambda kind: "other")
        assert f'"coder-eval[other]=={VERSION}"' in dockerfile(export(tmp_path)[1])

    def test_a_task_without_an_extra_criterion_installs_no_extra(self, tmp_path: Path) -> None:
        assert f'"coder-eval=={VERSION}"' in dockerfile(export(tmp_path)[1])

    def test_the_wheels_directory_always_exists(self, tmp_path: Path) -> None:
        assert (export(tmp_path)[1] / "environment" / "coder-eval-wheels" / "README.md").is_file()

    def test_no_secret_value_reaches_any_exported_file(self, tmp_path: Path) -> None:
        secret = "sk-ant-planted-secret-value"  # noqa: S105 — a leak canary, not a credential
        _, out = export(tmp_path, environ={"ANTHROPIC_API_KEY": secret, "MY_TOKEN": secret})
        for path in out.rglob("*"):
            if path.is_file():
                assert secret.encode() not in path.read_bytes(), path

    def test_task_toml_parses_with_tomllib_for_hostile_text(self, tmp_path: Path) -> None:
        """Tags are kebab-case by schema, so the description carries the hostile text."""
        hostile = 'a "quoted" \\ back\nslash ]] [x] = ünï'
        assert read_toml(export(tmp_path, {"description": hostile})[1])["task"]["description"] == hostile

    @pytest.mark.parametrize("field", ["working_dir", "image"])
    def test_a_newline_in_working_dir_is_refused(self, tmp_path: Path, field: str) -> None:
        value = "/app\nRUN curl evil" if field == "working_dir" else "ubuntu\nRUN curl evil"
        with pytest.raises(TaskNotExportableError, match="control character"):
            render(tmp_path, {"sandbox": {"driver": "docker", "docker": {field: value}}})

    def test_the_agent_phase_task_yaml_has_no_criteria_and_no_reference(self, tmp_path: Path) -> None:
        (tmp_path / "reference").mkdir()
        (tmp_path / "reference" / "a.txt").write_text("a", encoding="utf-8")
        emitted = read_yaml(export(tmp_path, {"reference": {"directory": "reference"}})[1], AGENT_TASK)
        assert emitted["success_criteria"] == []
        assert "reference" not in emitted

    def test_write_tree_refuses_a_path_outside_the_output(self, tmp_path: Path) -> None:
        tree = ExportTree(files={PurePosixPath("../escaped.txt"): "x"})
        with pytest.raises(UnsafeExportPathError):
            write_tree(tree, tmp_path / "out")
        assert not (tmp_path / "escaped.txt").exists()

    def test_plugins_are_copied_and_rewritten(self, tmp_path: Path) -> None:
        """Baked under its own directory name: a plugin with no manifest name is named after it."""
        plugin = tmp_path / "my-plugin" / "skills" / "hello"
        plugin.mkdir(parents=True)
        (plugin / "SKILL.md").write_text("---\nname: hello\ndescription: d\n---\nsay hi\n", encoding="utf-8")
        overrides = {"agent": {"type": "claude-code", "plugins": [{"type": "local", "path": "$PLUGIN_ROOT"}]}}
        _, out = export(tmp_path, overrides, environ={"PLUGIN_ROOT": str(tmp_path / "my-plugin")})
        baked = out / "environment" / "coder-eval-task" / "plugins" / "0" / "my-plugin"
        assert (baked / "skills" / "hello" / "SKILL.md").is_file()
        expected = [{"type": "local", "path": f"{AGENT_TASK_DIR}/plugins/0/my-plugin"}]
        assert read_yaml(out, AGENT_TASK)["agent"]["plugins"] == expected
        assert read_yaml(out, "tests/task.yaml")["agent"]["plugins"] == expected

    def test_no_compose_file_without_extra_mounts(self, tmp_path: Path) -> None:
        tree, out = export(tmp_path)
        assert not (out / "environment" / "docker-compose.yaml").exists()
        assert not any("not portable" in warning for warning in tree.warnings)

    def test_extra_mounts_write_a_compose_file_and_warn(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        data = tmp_path_factory.mktemp("data")
        docker = {"image": "byod-custom-image:0.1.0", "extra_mounts": [f"{data}:/data:ro"]}
        tree, out = export(tmp_path, {"sandbox": {"driver": "docker", "docker": docker}})
        compose = read_yaml(out, "environment/docker-compose.yaml")
        assert compose == {"services": {"main": {"volumes": [f"{data}:/data:ro"]}}}
        assert any("not portable" in warning for warning in tree.warnings)

    def test_telemetry_setting_is_forwarded_by_name(self, tmp_path: Path) -> None:
        overrides = {"sandbox": {"driver": "docker", "docker": {"env_passthrough_extra": ["TELEMETRY_ENABLED"]}}}
        text = (export(tmp_path, overrides)[1] / "task.toml").read_text(encoding="utf-8")
        assert text.count(f'"TELEMETRY_ENABLED" = "{passthrough("TELEMETRY_ENABLED")}"') == 2, "once per section"

    @pytest.mark.parametrize("name", FORWARDED_SETTINGS)
    def test_forwarded_settings_are_settings_fields(self, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
        """Each name moves `load_settings()`, so it cannot drift from `schema/settings.py`."""
        monkeypatch.delenv(name, raising=False)
        default = load_settings(dotenv=None)
        other = {"EVALUATION_BACKEND": "bedrock"}.get(name, "false" if default.model_dump()[name.lower()] else "true")
        monkeypatch.setenv(name, other)
        assert load_settings(dotenv=None) != default

    def test_a_non_empty_output_that_is_not_an_export_is_refused(self, tmp_path: Path) -> None:
        out = tmp_path / "out"
        (out / "tests").mkdir(parents=True)
        (out / "tests" / "keep.py").write_text("mine", encoding="utf-8")
        with pytest.raises(UnsafeExportPathError, match="not an earlier export"):
            write_tree(render(tmp_path), out)
        assert (out / "tests" / "keep.py").read_text(encoding="utf-8") == "mine"

    def test_an_existing_output_is_overwritten_and_the_reference_replaced(self, tmp_path: Path) -> None:
        (tmp_path / "reference").mkdir()
        (tmp_path / "reference" / "a.txt").write_text("a", encoding="utf-8")
        out = tmp_path / "out"
        (out / "tests" / "reference").mkdir(parents=True)
        (out / "tests" / "reference" / "stale.txt").write_text("old", encoding="utf-8")
        (out / "task.toml").write_text("stale", encoding="utf-8")
        write_tree(render(tmp_path, {"reference": {"directory": "reference"}}), out)
        assert sorted(p.name for p in (out / "tests" / "reference").iterdir()) == ["a.txt"]
        assert read_toml(out)["task"]["name"] == "coder-eval/greet"


class TestWhatTheExportCannotHonor:
    def test_docker_build_arguments_are_refused(self, tmp_path: Path) -> None:
        overrides = docker_task(tmp_path, "FROM ubuntu:24.04\nARG GREETING\n", build={"args": {"GREETING": "hi"}})
        with pytest.raises(TaskNotExportableError, match="build args"):
            render(tmp_path, overrides)

    @pytest.mark.parametrize(
        "overrides",
        [
            {"success_criteria": [{"type": "run_command", "command": "cp -r $TASK_DIR/x .", "description": "d"}]},
            {"pre_run": [{"command": 'cat "${TASK_DIR}/seed.txt"'}]},
            {
                "success_criteria": [
                    {"type": "json_check", "path": "o.json", "json_schema": "$TASK_DIR/s.json", "description": "d"}
                ]
            },
            {
                "success_criteria": [
                    {"type": "llm_judge", "prompt": "p", "files": ["$TASK_DIR/rubric.md"], "description": "d"}
                ]
            },
        ],
        ids=["criterion", "pre_run", "json_schema", "judge_files"],
    )
    def test_reading_the_task_directory_is_refused_before_the_export(
        self, tmp_path: Path, overrides: dict[str, object]
    ) -> None:
        with pytest.raises(PlanRefusedError, match=r"\$TASK_DIR is not staged"):
            render(tmp_path, overrides)

    def test_an_unknown_criterion_type_is_a_refusal(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from coder_eval.reports.harbor import portability

        monkeypatch.delitem(portability._PORTABILITY_BY_TYPE, "file_exists")
        with pytest.raises(TaskNotExportableError, match="no Harbor-export portability classification"):
            render(tmp_path)

    def test_settings_harbor_does_not_apply_are_warned(self, tmp_path: Path) -> None:
        sandbox = {
            "driver": "docker",
            "docker": {"grade_isolation": "fresh", "user": "root", "integrity": True},
            "limits": {"max_pids": 64},
        }
        warnings = render(tmp_path, {"sandbox": sandbox}).warnings
        assert any("limits.max_pids" in w for w in warnings)
        assert any("grade_isolation" in w for w in warnings)
        assert "Harbor does not apply sandbox.docker.user: root; the export drops it." in warnings
        assert "Harbor does not apply sandbox.docker.integrity: true; the export drops it." in warnings

    def test_the_default_user_is_not_warned(self, tmp_path: Path) -> None:
        """Every docker task has it; a warning on each would be noise."""
        warnings = render(tmp_path, {"sandbox": {"driver": "docker"}}).warnings
        assert not any("docker.user" in w for w in warnings)
        assert not any("docker.integrity" in w for w in warnings)

    def test_a_dockerfile_that_is_not_utf8_is_refused(self, tmp_path: Path) -> None:
        overrides = docker_task(tmp_path, "FROM ubuntu:24.04\n")
        (tmp_path / "environment" / "Dockerfile").write_bytes(b"FROM ubuntu\n\xff\xfe\n")
        with pytest.raises(TaskNotExportableError, match="cannot be read"):
            render(tmp_path, overrides)

    def test_a_trailing_line_continuation_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(TaskNotExportableError, match="line continuation"):
            render(tmp_path, docker_task(tmp_path, "FROM ubuntu:24.04\nRUN echo \\\n"))

    def test_a_dollar_in_working_dir_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(TaskNotExportableError, match="`\\$`"):
            render(tmp_path, {"sandbox": {"driver": "docker", "docker": {"working_dir": "/home/$USER"}}})

    def test_a_non_root_user_is_restored_after_the_install_layer(self, tmp_path: Path) -> None:
        _, out = export(tmp_path, docker_task(tmp_path, "FROM ubuntu:24.04\nUSER app\n"))
        text = dockerfile(out)
        assert text.index("USER root") < text.index("uv tool install") < text.rindex("USER app")
        assert text.rstrip().endswith("USER app")

    def test_a_root_image_gets_no_user_line(self, tmp_path: Path) -> None:
        assert "USER" not in dockerfile(export(tmp_path)[1])

    def test_an_env_name_that_is_not_a_variable_name_is_refused(self, tmp_path: Path) -> None:
        overrides = {"sandbox": {"driver": "docker", "docker": {"env_passthrough_extra": ['FOO}"x']}}}
        with pytest.raises(TaskNotExportableError, match="not environment variable names"):
            render(tmp_path, overrides)

    def test_an_env_pattern_is_refused_as_a_pattern(self, tmp_path: Path) -> None:
        overrides = {"sandbox": {"driver": "docker", "docker": {"env_passthrough_extra": ["MYTOOL_*"]}}}
        with pytest.raises(TaskNotExportableError, match=r"pattern\(s\) \['MYTOOL_\*'\] cannot be exported"):
            render(tmp_path, overrides)

    def test_an_emoji_description_parses(self, tmp_path: Path) -> None:
        assert read_toml(export(tmp_path, {"description": "party 🎉"})[1])["task"]["description"] == "party 🎉"


class TestTheWriter:
    def test_an_output_inside_a_copied_source_is_refused(self, tmp_path: Path) -> None:
        (tmp_path / "reference").mkdir()
        (tmp_path / "reference" / "a.txt").write_text("a", encoding="utf-8")
        tree = render(tmp_path, {"reference": {"directory": "reference"}})
        with pytest.raises(UnsafeExportPathError, match="overlaps"):
            write_tree(tree, tmp_path / "reference" / "out")
        assert (tmp_path / "reference").is_dir()

    def test_a_re_export_drops_what_the_earlier_one_generated_and_keeps_the_wheels(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        data = tmp_path_factory.mktemp("data")
        mounted = {"image": "byod-custom-image:0.1.0", "extra_mounts": [f"{data}:/data:ro"]}
        _, out = export(tmp_path, {"sandbox": {"driver": "docker", "docker": mounted}})
        wheel = out / "environment" / "coder-eval-wheels" / "coder_eval-1.0.0-py3-none-any.whl"
        wheel.write_text("a wheel", encoding="utf-8")
        write_tree(render(tmp_path), out)
        assert not (out / "environment" / "docker-compose.yaml").exists()
        assert wheel.read_text(encoding="utf-8") == "a wheel"
