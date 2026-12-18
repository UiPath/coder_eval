"""Loading a task or an experiment YAML, and the paths each resolves."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from coder_eval.resolve import load as load_module
from coder_eval.resolve.contract import TaskDefinitionError
from coder_eval.resolve.load import (
    authored_tags,
    authored_task_id,
    default_experiment_path,
    load_experiment,
    load_experiments,
    load_task,
    repo_root,
    resolve_template_source_paths,
)
from coder_eval.schema.inputs.credentials import credential_free_environ, credential_names
from coder_eval.schema.inputs.templates import RepoSource, TemplateDirSource
from coder_eval.schema.settings import Settings
from tests.test_wheel_default_experiment import PACKAGED
from tests.unit.resolve.conftest import REPO, write_task_yaml


class TestLoadTask:
    def test_returns_the_task_its_yaml_and_the_authored_mapping(self, tmp_path: Path) -> None:
        task_file = write_task_yaml(tmp_path, "task-x", agent={"type": "claude-code"})
        loaded = load_task(task_file, environ={})
        assert loaded.task.task_id == "task-x"
        assert "task-x" in loaded.source_yaml
        assert isinstance(loaded.source_yaml, str)
        assert loaded.authored == yaml.safe_load(loaded.source_yaml)

    def test_missing_file_raises(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError, match="Task file not found"):
            load_task(tmp_path / "nope.yaml", environ={})

    def test_a_directory_raises_with_the_glob_hint(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match=r"(?s)got a directory.*\*\.yaml"):
            load_task(tmp_path, environ={})

    def test_a_framework_bug_in_path_resolution_is_not_an_authoring_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def broken(*_args: object, **_kwargs: object) -> None:
            raise KeyError("bug")

        monkeypatch.setattr(load_module, "resolve_template_paths", broken)
        with pytest.raises(KeyError, match="bug"):
            load_task(write_task_yaml(tmp_path, "t"), environ={})

    def test_a_task_without_a_prompt_loads(self, tmp_path: Path) -> None:
        """An experiment layer may supply the prompt; the rule runs on the resolved task."""
        task_file = write_task_yaml(tmp_path, "t", initial_prompt=None)
        assert load_task(task_file, environ={}).task.initial_prompt is None

    def test_a_none_agent_task_without_a_prompt_loads(self, tmp_path: Path) -> None:
        task_file = write_task_yaml(tmp_path, "t", agent={"type": "none"}, initial_prompt=None)
        assert load_task(task_file, environ={}).task.initial_prompt is None

    def test_a_simulation_task_without_a_prompt_loads(self, tmp_path: Path) -> None:
        task_file = write_task_yaml(
            tmp_path,
            "t",
            initial_prompt=None,
            simulation={"enabled": True, "persona": "a user", "goal": "get it done"},
        )
        assert load_task(task_file, environ={}).task.initial_prompt is None

    def test_a_template_path_resolves_against_the_task_directory(self, tmp_path: Path) -> None:
        task_file = write_task_yaml(
            tmp_path, "t", sandbox={"driver": "tempdir", "template_sources": [{"type": "template_dir", "path": "tpl"}]}
        )
        sources = load_task(task_file, environ={}).task.sandbox.template_sources
        assert sources is not None
        assert sources[0].path == str((tmp_path / "tpl").resolve())  # type: ignore[attr-defined]

    def test_an_undefined_template_var_is_wrapped(self, tmp_path: Path) -> None:
        task_file = write_task_yaml(
            tmp_path,
            "t",
            sandbox={"driver": "tempdir", "template_sources": [{"type": "template_dir", "path": "$NOPE"}]},
        )
        with pytest.raises(TaskDefinitionError, match=r"^Invalid task definition: .*\$NOPE"):
            load_task(task_file, environ={})

    def test_a_criterion_regex_that_does_not_compile_is_refused(self, tmp_path: Path) -> None:
        task_file = write_task_yaml(
            tmp_path,
            "t",
            success_criteria=[{"type": "command_executed", "command_pattern": "[", "description": "d"}],
        )
        refusal = r"(?s)^Invalid task definition: .*command_pattern is not a valid regex"
        with pytest.raises(TaskDefinitionError, match=refusal):
            load_task(task_file, environ={})

    def test_a_criterion_flag_too_large_for_re_is_refused_not_skipped(self, tmp_path: Path) -> None:
        """``re`` raises ``OverflowError`` here; it must reach ``plan`` as a refusal."""
        criterion = {"type": "file_matches_regex", "path": "a", "pattern": "a", "flags": 1 << 40, "description": "d"}
        task_file = write_task_yaml(tmp_path, "t", success_criteria=[criterion])
        refusal = r"(?s)^Invalid task definition: .*file_matches_regex\.pattern is not a valid regex"
        with pytest.raises(TaskDefinitionError, match=refusal):
            load_task(task_file, environ={})

    def test_a_criterion_type_that_is_not_a_string_is_refused(self, tmp_path: Path) -> None:
        criterion = {"type": ["file_exists"], "path": "a", "description": "d"}
        task_file = write_task_yaml(tmp_path, "t", success_criteria=[criterion])
        refusal = r"(?s)^Invalid task definition: .*found using 'type' does not match any of the expected tags"
        with pytest.raises(TaskDefinitionError, match=refusal):
            load_task(task_file, environ={})

    @pytest.mark.parametrize("agent_type", ["claude-code", None], ids=["kind", "no-kind"])
    def test_an_agent_key_that_is_not_a_string_is_refused(self, tmp_path: Path, agent_type: str | None) -> None:
        task_file = tmp_path / "t.yaml"
        agent = f"agent: {{type: {agent_type or 'null'}, on: 1}}\n"
        task_file.write_text(
            "task_id: t\ndescription: d\ninitial_prompt: p\nsandbox: {driver: tempdir}\n" + agent, encoding="utf-8"
        )
        refusal = r"(?s)^Invalid task definition: .*\nagent\.\S+\n  Keys should be strings"
        with pytest.raises(TaskDefinitionError, match=refusal):
            load_task(task_file, environ={})

    @pytest.mark.parametrize(
        ("authored", "named"),
        [
            ({"suite_id": "x"}, "suite_id"),
            ({"row_id": "y"}, "row_id"),
            ({"suite_id": "x", "row_id": "y"}, "row_id, suite_id"),
        ],
        ids=["suite_id", "row_id", "both"],
    )
    def test_an_authored_suite_id_or_row_id_is_refused(
        self, tmp_path: Path, authored: dict[str, str], named: str
    ) -> None:
        task_file = write_task_yaml(tmp_path, "t", **authored)
        refusal = rf"^Invalid task definition: .* sets {named}; only the dataset expander sets them"
        with pytest.raises(TaskDefinitionError, match=refusal):
            load_task(task_file, environ={})

    def test_a_dockerfile_path_resolves_and_must_exist(self, tmp_path: Path) -> None:
        (tmp_path / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
        task_file = write_task_yaml(
            tmp_path, "t", sandbox={"driver": "docker", "docker": {"dockerfile_path": "Dockerfile"}}
        )
        assert load_task(task_file, environ={}).task.sandbox.docker.dockerfile_path == str(tmp_path / "Dockerfile")

    def test_a_dockerfile_path_expands_from_the_given_environ(self, tmp_path: Path) -> None:
        (tmp_path / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
        task_file = write_task_yaml(
            tmp_path, "t", sandbox={"driver": "docker", "docker": {"dockerfile_path": "$HERE/Dockerfile"}}
        )
        loaded = load_task(task_file, environ={"HERE": str(tmp_path)})
        assert loaded.task.sandbox.docker.dockerfile_path == str(tmp_path / "Dockerfile")

    def test_a_missing_dockerfile_is_wrapped(self, tmp_path: Path) -> None:
        task_file = write_task_yaml(
            tmp_path, "t", sandbox={"driver": "docker", "docker": {"dockerfile_path": "Dockerfile"}}
        )
        with pytest.raises(ValueError, match=r"Invalid task definition: .*Dockerfile not found"):
            load_task(task_file, environ={})


class TestTheLegacyKeys:
    def test_a_legacy_key_is_set_aside_and_kept_in_authored(self, tmp_path: Path) -> None:
        task_file = write_task_yaml(tmp_path, "t", max_iterations=2, llm_reviewer={"enabled": False})
        loaded = load_task(task_file, environ={})
        assert loaded.task.task_id == "t"
        assert loaded.authored["max_iterations"] == 2
        assert loaded.authored["llm_reviewer"] == {"enabled": False}

    def test_a_misspelled_legacy_key_is_still_refused(self, tmp_path: Path) -> None:
        task_file = write_task_yaml(tmp_path, "t", max_iteration=2)
        with pytest.raises(TaskDefinitionError, match="max_iteration"):
            load_task(task_file, environ={})


class TestTheCredentialFilter:
    """What resolution is allowed to expand into a path."""

    def test_it_drops_a_declared_credential_and_a_credential_shaped_name(self) -> None:
        kept = credential_free_environ(
            {
                "HOME": "/h",
                "TASK_DIR": "/t",
                "ANTHROPIC_API_KEY": "sk-ant-TOPSECRET",
                "FOO_TOKEN": "t",
                "BAR_SECRET": "s",
                "DB_PASSWORD": "p",
            }
        )
        assert sorted(kept) == ["HOME", "TASK_DIR"]

    def test_it_matches_case_insensitively(self) -> None:
        """POSIX names are case-sensitive, so a lower-case spelling must not slip past."""
        assert credential_free_environ({"anthropic_api_key": "sk", "foo_token": "t", "keep": "x"}) == {"keep": "x"}

    def test_a_name_that_merely_contains_a_suffix_is_kept(self) -> None:
        assert sorted(credential_free_environ({"TOKEN_DIR": "/d", "KEYBOARD": "k"})) == ["KEYBOARD", "TOKEN_DIR"]

    def test_an_empty_environment_is_not_a_crash(self) -> None:
        assert credential_free_environ({}) == {}

    def test_the_filter_covers_every_marked_settings_field(self) -> None:
        """Read off the model, so a new credential is covered by marking it — no test edit.

        The link, not the count: asserting how many fields are marked would be the second list
        the marker exists to remove, and asserting the filter against ``credential_names()``
        alone would only check that function against itself.
        """
        marked = {
            name.upper()
            for name, field in Settings.model_fields.items()
            if isinstance(field.json_schema_extra, dict) and field.json_schema_extra.get("credential")
        }
        assert marked, "Settings declares at least one credential field"
        assert marked <= credential_names(), "every marked field's own name reaches the filter"
        assert credential_free_environ(dict.fromkeys(credential_names(), "secret")) == {}

    def test_every_alias_of_a_marked_field_is_covered(self) -> None:
        assert "UIPATH_AI_CONNECTION_STRING" in credential_names()
        assert "APPLICATIONINSIGHTS_CONNECTION_STRING" in credential_names()

    def test_a_withheld_name_says_so_rather_than_reading_as_a_typo(self, tmp_path: Path) -> None:
        source = TemplateDirSource(path="$MY_API_KEY/skill")
        with pytest.raises(TaskDefinitionError, match="withheld from task resolution deliberately") as exc:
            resolve_template_source_paths([source], base_dir=tmp_path, environ={})
        assert "$MY_API_KEY" in str(exc.value)

    def test_an_ordinary_undefined_name_gets_no_withheld_clause(self, tmp_path: Path) -> None:
        source = TemplateDirSource(path="$PLUGIN_PATH/skill")
        with pytest.raises(ValueError, match="references undefined environment variable") as exc:
            resolve_template_source_paths([source], base_dir=tmp_path, environ={})
        assert "withheld" not in str(exc.value)


class TestAuthoredTags:
    @pytest.mark.parametrize(
        "text",
        [
            "task_id: [unclosed\n",
            "- a\n- b\n",
            "task_id: t\ntags: [1, 2]\n",
            "task_id: t\ntags: smoke\n",
            "task_id: t\ntags: [Not_Kebab]\n",
        ],
        ids=["yaml-error", "list-document", "non-string-tags", "tags-not-a-list", "tag-the-model-refuses"],
    )
    def test_tags_that_cannot_be_read_are_none(self, tmp_path: Path, text: str) -> None:
        path = tmp_path / "t.yaml"
        path.write_text(text, encoding="utf-8")
        assert authored_tags(path) is None

    def test_a_missing_file_is_none(self, tmp_path: Path) -> None:
        assert authored_tags(tmp_path / "absent.yaml") is None

    def test_a_file_with_no_tags_key_has_the_empty_set(self, tmp_path: Path) -> None:
        path = tmp_path / "t.yaml"
        path.write_text("task_id: t\n", encoding="utf-8")
        assert authored_tags(path) == frozenset()

    def test_the_tags_are_the_set(self, tmp_path: Path) -> None:
        path = tmp_path / "t.yaml"
        path.write_text("task_id: t\ntags: [smoke, slow]\n", encoding="utf-8")
        assert authored_tags(path) == frozenset({"smoke", "slow"})

    def test_a_yaml_set_is_read_as_the_task_model_reads_it(self, tmp_path: Path) -> None:
        path = tmp_path / "t.yaml"
        path.write_text("task_id: t\ntags: !!set {smoke: null, slow: null}\n", encoding="utf-8")
        assert authored_tags(path) == frozenset({"smoke", "slow"})


class TestAuthoredTaskId:
    def test_the_id_is_the_files_own(self, tmp_path: Path) -> None:
        path = tmp_path / "t.yaml"
        path.write_text("task_id: own_id\nagnet: {}\n", encoding="utf-8")
        assert authored_task_id(path) == "own_id"

    @pytest.mark.parametrize(
        "text",
        [
            "task_id: [unclosed\n",
            "- a\n- b\n",
            "task_id: 7\n",
            "task_id: ''\n",
            "description: d\n",
            "task_id: t\ncreated: 2024-02-30\n",
            f"task_id: t\nn: {'9' * 4301}\n",
        ],
        ids=["yaml-error", "list-document", "non-string-id", "empty-id", "no-id", "invalid-date", "too-long-integer"],
    )
    def test_an_id_that_cannot_be_read_is_none(self, tmp_path: Path, text: str) -> None:
        path = tmp_path / "t.yaml"
        path.write_text(text, encoding="utf-8")
        assert authored_task_id(path) is None

    def test_a_missing_file_is_none(self, tmp_path: Path) -> None:
        assert authored_task_id(tmp_path / "absent.yaml") is None

    def test_a_file_that_is_not_utf8_is_none(self, tmp_path: Path) -> None:
        path = tmp_path / "t.yaml"
        path.write_bytes(b"task_id: \xff\xfe\n")
        assert authored_task_id(path) is None


class TestTheDockerfileSinkNeverNamesAnExpandedValue:
    def test_a_missing_dockerfile_behind_a_variable_withholds_the_value(self, tmp_path: Path) -> None:
        secret = tmp_path / "sk-ant-TOPSECRET"
        task_file = write_task_yaml(
            tmp_path, "t", sandbox={"driver": "docker", "docker": {"dockerfile_path": "$SECRET_HOME/Dockerfile"}}
        )
        with pytest.raises(ValueError, match="Dockerfile not found") as exc:
            load_task(task_file, environ={"SECRET_HOME": str(secret)})
        message = str(exc.value)
        assert "sk-ant-TOPSECRET" not in message
        assert "$SECRET_HOME" in message
        assert "withheld deliberately" in message

    def test_a_withheld_variable_says_so_rather_than_reading_as_a_typo(self, tmp_path: Path) -> None:
        """The credential filter leaves the `$NAME` in the path, which reads as a typo otherwise."""
        task_file = write_task_yaml(
            tmp_path, "t", sandbox={"driver": "docker", "docker": {"dockerfile_path": "$MY_DOCKER_KEY/Dockerfile"}}
        )
        with pytest.raises(ValueError, match="withheld from task resolution deliberately") as exc:
            load_task(task_file, environ=credential_free_environ({"MY_DOCKER_KEY": "sk-ant-TOPSECRET"}))
        assert "sk-ant-TOPSECRET" not in str(exc.value)

    def test_a_missing_dockerfile_with_no_variable_still_names_the_path(self, tmp_path: Path) -> None:
        """Nothing expanded, so there is nothing to withhold and the message stays useful."""
        task_file = write_task_yaml(
            tmp_path, "t", sandbox={"driver": "docker", "docker": {"dockerfile_path": "Dockerfile"}}
        )
        with pytest.raises(ValueError, match=r"Dockerfile not found: .*Dockerfile"):
            load_task(task_file, environ={})


class TestResolveTemplateSourcePaths:
    def test_defined_env_var_expands(self, tmp_path: Path) -> None:
        target = tmp_path / "skill"
        target.mkdir()
        source = TemplateDirSource(path="$MY_SKILL_PATH")
        resolve_template_source_paths([source], base_dir=tmp_path, environ={"MY_SKILL_PATH": str(target)})
        assert source.path == str(target)

    def test_defined_env_var_curly_brace_form(self, tmp_path: Path) -> None:
        target = tmp_path / "skill"
        target.mkdir()
        source = TemplateDirSource(path="${MY_SKILL_PATH}")
        resolve_template_source_paths([source], base_dir=tmp_path, environ={"MY_SKILL_PATH": str(target)})
        assert source.path == str(target)

    def test_undefined_env_var_raises(self, tmp_path: Path) -> None:
        source = TemplateDirSource(path="$NONEXISTENT_SKILL_VAR")
        with pytest.raises(ValueError, match=r"\$NONEXISTENT_SKILL_VAR"):
            resolve_template_source_paths([source], base_dir=tmp_path, environ={})

    def test_undefined_env_var_error_names_the_variable(self, tmp_path: Path) -> None:
        source = TemplateDirSource(path="$MISSING_ONE/sub/${MISSING_TWO}")
        with pytest.raises(ValueError, match="undefined environment variable") as exc_info:
            resolve_template_source_paths([source], base_dir=tmp_path, environ={})
        msg = str(exc_info.value)
        assert "$MISSING_ONE" in msg
        assert "$MISSING_TWO" in msg

    def test_absolute_path_without_env_vars_unchanged(self, tmp_path: Path) -> None:
        abs_path = str(tmp_path / "existing")
        source = TemplateDirSource(path=abs_path)
        resolve_template_source_paths([source], base_dir=tmp_path, environ={})
        assert source.path == abs_path

    def test_relative_path_resolved_against_base_dir(self, tmp_path: Path) -> None:
        source = TemplateDirSource(path="templates/my-skill")
        resolve_template_source_paths([source], base_dir=tmp_path, environ={})
        assert source.path == str((tmp_path / "templates" / "my-skill").resolve())

    def test_env_var_pattern_does_not_match_dataset_row_var(self, tmp_path: Path) -> None:
        source = TemplateDirSource(path="${row.field}")
        resolve_template_source_paths([source], base_dir=tmp_path, environ={})
        assert "row.field" in source.path

    def test_non_template_dir_sources_are_skipped(self, tmp_path: Path) -> None:
        repo = RepoSource(url="https://example.invalid/repo.git")
        resolve_template_source_paths([repo], base_dir=tmp_path, environ={})
        assert repo.url == "https://example.invalid/repo.git"

    def test_env_var_with_path_suffix(self, tmp_path: Path) -> None:
        skills = tmp_path / "skills"
        skills.mkdir()
        source = TemplateDirSource(path="$SKILLS_ROOT/composer")
        resolve_template_source_paths([source], base_dir=tmp_path, environ={"SKILLS_ROOT": str(skills)})
        assert source.path == str(skills / "composer")


class TestLoadExperiment:
    def test_load_default_experiment(self) -> None:
        exp = load_experiment(REPO / "experiments" / "default.yaml", environ={})
        assert exp.experiment_id == "default"
        assert len(exp.variants) == 1
        assert exp.variants[0].variant_id == "default"

    def test_load_custom_experiment(self, tmp_path: Path) -> None:
        exp_data = {
            "experiment_id": "model-comparison",
            "description": "Compare models",
            "defaults": {"agent": {"permission_mode": "bypassPermissions"}},
            "variants": [
                {"variant_id": "sonnet", "agent": {"model": "claude-sonnet-4-20250514"}},
                {"variant_id": "opus", "agent": {"model": "claude-opus-4-20250514"}},
            ],
        }
        exp_file = tmp_path / "test-experiment.yaml"
        exp_file.write_text(yaml.dump(exp_data), encoding="utf-8")
        exp = load_experiment(exp_file, environ={})
        assert exp.experiment_id == "model-comparison"
        assert len(exp.variants) == 2

    @staticmethod
    def _with_dockerfile(tmp_path: Path, layer: str, dockerfile_path: str) -> Path:
        docker = {"sandbox": {"driver": "docker", "docker": {"dockerfile_path": dockerfile_path}}}
        variant = {"variant_id": "v", **(docker if layer == "variant" else {})}
        defaults = {"defaults": docker} if layer == "defaults" else {}
        exp_data = {"experiment_id": "e", "variants": [variant], **defaults}
        exp_file = tmp_path / "exp" / "e.yaml"
        exp_file.parent.mkdir(exist_ok=True)
        exp_file.write_text(yaml.dump(exp_data), encoding="utf-8")
        return exp_file

    @pytest.mark.parametrize("layer", ["defaults", "variant"])
    def test_a_layer_dockerfile_resolves_against_the_experiment_file(self, tmp_path: Path, layer: str) -> None:
        exp_file = self._with_dockerfile(tmp_path, layer, "images/Dockerfile")
        (exp_file.parent / "images").mkdir()
        (exp_file.parent / "images" / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
        exp = load_experiment(exp_file, environ={})
        sandbox = exp.defaults.sandbox if layer == "defaults" else exp.variants[0].sandbox  # type: ignore[union-attr]
        assert sandbox is not None
        assert sandbox.docker.dockerfile_path == str((exp_file.parent / "images" / "Dockerfile").resolve())

    @pytest.mark.parametrize("layer", ["defaults", "variant"])
    def test_a_missing_layer_dockerfile_is_refused(self, tmp_path: Path, layer: str) -> None:
        exp_file = self._with_dockerfile(tmp_path, layer, "missing/Dockerfile")
        shown = re.escape(repr(str(exp_file.parent / "missing" / "Dockerfile")))
        with pytest.raises(ValueError, match=rf"Invalid experiment definition: Dockerfile not found: .*{shown}"):
            load_experiment(exp_file, environ={})

    def test_load_nonexistent_file(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            load_experiment(tmp_path / "nonexistent.yaml", environ={})

    def test_load_invalid_yaml(self, tmp_path: Path) -> None:
        exp_file = tmp_path / "bad.yaml"
        exp_file.write_text("experiment_id: 123\nvariants: not-a-list", encoding="utf-8")
        with pytest.raises(ValueError, match="Invalid experiment"):
            load_experiment(exp_file, environ={})

    @pytest.mark.parametrize(
        ("text", "problem"),
        [
            ("", "holds nothing, not a mapping"),
            ("- experiment_id: e\n", "holds list, not a mapping"),
            ("experiment_id: e\non: push\nvariants: [{variant_id: v}]\n", r"has non-string top-level key\(s\) True"),
        ],
        ids=["empty", "list", "unquoted-on"],
    )
    def test_a_document_that_is_not_an_experiment_mapping_is_refused(
        self, tmp_path: Path, text: str, problem: str
    ) -> None:
        exp_file = tmp_path / "e.yaml"
        exp_file.write_text(text, encoding="utf-8")
        shown = re.escape(str(exp_file))
        with pytest.raises(ValueError, match=rf"^Invalid experiment definition: {shown} {problem}"):
            load_experiment(exp_file, environ={})

    def test_a_variant_agent_key_that_is_not_a_string_is_refused(self, tmp_path: Path) -> None:
        exp_file = tmp_path / "e.yaml"
        exp_file.write_text(
            "experiment_id: e\nvariants:\n  - {variant_id: v, agent: {model: m, on: 1}}\n", encoding="utf-8"
        )
        refusal = r"(?s)^Invalid experiment definition: .*\nvariants\.0\.agent\.\S+\n  Input should be a valid string"
        with pytest.raises(ValueError, match=refusal):
            load_experiment(exp_file, environ={})

    def test_variant_template_paths_resolve_against_the_experiment_directory(self, tmp_path: Path) -> None:
        exp_file = tmp_path / "exp.yaml"
        exp_file.write_text(
            yaml.dump(
                {
                    "experiment_id": "e",
                    "defaults": {"template_sources": [{"type": "template_dir", "path": "shared"}]},
                    "variants": [{"variant_id": "v", "template_sources": [{"type": "template_dir", "path": "extra"}]}],
                }
            ),
            encoding="utf-8",
        )
        exp = load_experiment(exp_file, environ={})
        assert exp.defaults is not None
        assert exp.defaults.template_sources is not None
        assert exp.defaults.template_sources[0].path == str((tmp_path / "shared").resolve())  # type: ignore[attr-defined]
        assert exp.variants[0].template_sources is not None
        assert exp.variants[0].template_sources[0].path == str((tmp_path / "extra").resolve())  # type: ignore[attr-defined]


class TestLoadExperiments:
    def test_none_loads_the_default_as_its_own_baseline(self) -> None:
        exp, default_exp = load_experiments(None, environ={})
        assert exp is default_exp
        assert exp.experiment_id == "default"

    def test_a_custom_file_is_paired_with_the_default(self, tmp_path: Path) -> None:
        exp_file = tmp_path / "custom.yaml"
        exp_file.write_text(yaml.dump({"experiment_id": "custom", "variants": [{"variant_id": "v"}]}), encoding="utf-8")
        exp, default_exp = load_experiments(exp_file, environ={})
        assert exp.experiment_id == "custom"
        assert default_exp.experiment_id == "default"

    def test_a_missing_custom_file_raises(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            load_experiments(tmp_path / "absent.yaml", environ={})


class TestRepoRoot:
    def test_repo_root_holds_the_package(self) -> None:
        assert (repo_root() / "src" / "coder_eval" / "__init__.py").is_file()

    def test_default_experiment_is_the_checkout_file_in_a_checkout(self) -> None:
        assert default_experiment_path() == REPO / "experiments" / "default.yaml"
        assert default_experiment_path().is_file()

    def test_default_experiment_falls_back_to_the_packaged_copy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The fallback names the file the wheel's ``force-include`` ships (tests/test_wheel_default_experiment.py)."""
        monkeypatch.setattr(load_module, "repo_root", lambda: tmp_path)
        assert default_experiment_path().as_posix().endswith(PACKAGED)
