"""What ``agent.plugins`` offers: resolution, every refusal, and the digests.

How a plugin directory is *read* moved to `tests/unit/schema/test_plugin_layout.py` with the
readers themselves; what stays here is what `resolve` adds on top."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from coder_eval.kernel.digests import digest_tree
from coder_eval.resolve import plugins as plugins_module
from coder_eval.resolve.contract import TaskResolutionError
from coder_eval.resolve.plugins import (
    PluginReads,
    PluginStagingError,
    plugin_sources,
    resolve_plugin_path,
    scan_plugin_roots,
    scan_plugin_skills,
    validate_plugins,
)
from coder_eval.schema.inputs.agent_config import LocalPluginConfig, parse_agent_config
from coder_eval.schema.inputs.sandbox import SandboxConfig
from coder_eval.schema.inputs.task import TaskDefinition


def _skill(parent: Path, name: str, *, frontmatter_name: str | None = None) -> Path:
    skill_dir = parent / name
    skill_dir.mkdir(parents=True)
    declared = frontmatter_name if frontmatter_name is not None else name
    (skill_dir / "SKILL.md").write_text(f"---\nname: {declared}\ndescription: d\n---\nbody\n", encoding="utf-8")
    return skill_dir


def _manifest(root: Path, skills: object) -> None:
    (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "p", "skills": skills}), encoding="utf-8")


def _named(root: Path, name: str) -> None:
    (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")


def _local(path: Path | str) -> LocalPluginConfig:
    return {"type": "local", "path": str(path)}


def _scan(*paths: Path | str, environ: dict[str, str] | None = None) -> dict[str, Path]:
    return scan_plugin_skills([_local(p) for p in paths], environ=environ or {})


def _roots(*paths: Path | str, environ: dict[str, str] | None = None) -> dict[str, tuple[Path, bool]]:
    return scan_plugin_roots([_local(p) for p in paths], environ=environ or {})


class TestResolution:
    """What `resolve` adds on top of the layout reading, which moved to
    `tests/unit/schema/test_plugin_layout.py`: merging several roots, and where a path points."""

    def test_two_roots_merge(self, tmp_path: Path) -> None:
        _skill(tmp_path / "one" / "skills", "alpha")
        _skill(tmp_path / "two", "beta")
        assert set(_scan(tmp_path / "one", tmp_path / "two")) == {"alpha", "beta"}

    def test_a_relative_path_resolves_against_the_process_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        monkeypatch.chdir(tmp_path)
        assert _scan("plugin")["alpha"] == (tmp_path / "plugin" / "skills" / "alpha").resolve()

    def test_an_env_var_expands_from_the_given_mapping(self, tmp_path: Path) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        assert set(_scan("$PROBE_PLUGIN_ROOT", environ={"PROBE_PLUGIN_ROOT": str(tmp_path / "plugin")})) == {"alpha"}

    def test_a_bare_skills_directory_is_wrapped(self, tmp_path: Path) -> None:
        _skill(tmp_path / "bare", "alpha")
        _root, wrapped = _roots(tmp_path / "bare")["bare"]
        assert wrapped is True

    def test_a_manifest_plugin_is_not_wrapped(self, tmp_path: Path) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        _root, wrapped = _roots(tmp_path / "plugin")["plugin"]
        assert wrapped is False


class TestRefusals:
    def test_a_duplicate_skill_name_is_ambiguous(self, tmp_path: Path) -> None:
        _skill(tmp_path / "one" / "skills", "alpha")
        _skill(tmp_path / "two" / "skills", "alpha")
        with pytest.raises(PluginStagingError, match="ambiguous skill name 'alpha'"):
            _scan(tmp_path / "one", tmp_path / "two")

    def test_the_same_source_listed_twice_is_not_ambiguous(self, tmp_path: Path) -> None:
        _skill(tmp_path / "one" / "skills", "alpha")
        assert set(_scan(tmp_path / "one", tmp_path / "one")) == {"alpha"}

    def test_zero_skills_is_refused(self, tmp_path: Path) -> None:
        (tmp_path / "empty" / "skills").mkdir(parents=True)
        with pytest.raises(PluginStagingError, match="offers no skill"):
            _scan(tmp_path / "empty")

    def test_two_plugins_with_one_name_are_ambiguous(self, tmp_path: Path) -> None:
        _skill(tmp_path / "a" / ".claude" / "skills", "alpha")
        _skill(tmp_path / "b" / ".claude" / "skills", "beta")
        one, two = (tmp_path / "a" / ".claude").resolve(), (tmp_path / "b" / ".claude").resolve()
        with pytest.raises(PluginStagingError, match=r"ambiguous plugin name '\.claude'") as exc:
            _roots(one, two)
        assert str(one) in str(exc.value)
        assert str(two) in str(exc.value)
        assert ".claude-plugin/plugin.json" in str(exc.value)

    def test_the_same_plugin_root_listed_twice_is_not_ambiguous(self, tmp_path: Path) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        assert list(_roots(tmp_path / "plugin", tmp_path / "plugin")) == ["plugin"]

    def test_two_manifests_with_one_name_are_ambiguous(self, tmp_path: Path) -> None:
        for directory, skill in (("one", "alpha"), ("two", "beta")):
            _skill(tmp_path / directory / "skills", skill)
            _named(tmp_path / directory, "shared")
        with pytest.raises(PluginStagingError, match="ambiguous plugin name 'shared'"):
            _roots(tmp_path / "one", tmp_path / "two")

    def test_a_declared_skills_path_outside_the_root_is_refused(self, tmp_path: Path) -> None:
        _skill(tmp_path / "shared", "alpha")
        (tmp_path / "plugin").mkdir()
        _manifest(tmp_path / "plugin", ["../shared"])
        with pytest.raises(PluginStagingError, match=r"manifest skills path '\.\./shared' leaves the plugin root"):
            _scan(tmp_path / "plugin")

    def test_a_declared_skills_path_outside_the_root_is_refused_when_reading_roots(self, tmp_path: Path) -> None:
        _skill(tmp_path / "shared", "alpha")
        (tmp_path / "plugin").mkdir()
        _manifest(tmp_path / "plugin", ["../shared"])
        with pytest.raises(
            PluginStagingError, match=r"manifest skills path '\.\./shared' leaves the plugin root"
        ) as exc:
            _roots(tmp_path / "plugin")
        assert exc.value.path == "agent.plugins"

    @pytest.mark.parametrize("name", ["a/b", "..", ".", "a\\b"])
    def test_a_manifest_name_that_is_not_one_path_segment_is_refused(self, tmp_path: Path, name: str) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        _named(tmp_path / "plugin", name)
        with pytest.raises(PluginStagingError, match="is not one path segment"):
            _roots(tmp_path / "plugin")

    def test_plugin_names_that_differ_only_in_case_are_ambiguous(self, tmp_path: Path) -> None:
        """On a case-folding filesystem the second link would land inside the first's source."""
        _skill(tmp_path / "Foo" / "skills", "alpha")
        _skill(tmp_path / "other" / "foo" / "skills", "beta")
        with pytest.raises(PluginStagingError, match="ambiguous plugin name 'foo'"):
            _roots(tmp_path / "Foo", tmp_path / "other" / "foo")

    def test_skill_names_that_differ_only_in_case_are_ambiguous(self, tmp_path: Path) -> None:
        _skill(tmp_path / "one" / "skills", "Alpha")
        _skill(tmp_path / "two" / "skills", "alpha")
        with pytest.raises(PluginStagingError, match="ambiguous skill name 'alpha'"):
            _scan(tmp_path / "one", tmp_path / "two")

    @pytest.mark.parametrize("name", ["../../escaped", "/abs/path", "a/b", ".."])
    def test_a_skill_name_that_is_not_one_path_segment_is_refused(self, tmp_path: Path, name: str) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha", frontmatter_name=f'"{name}"')
        with pytest.raises(PluginStagingError, match=r"skill name .* is not one path segment"):
            _scan(tmp_path / "plugin")

    def test_a_manifest_name_holding_a_nul_is_refused(self, tmp_path: Path) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        _named(tmp_path / "plugin", "a\x00b")
        with pytest.raises(PluginStagingError, match="is not one path segment"):
            _roots(tmp_path / "plugin")

    def test_an_empty_manifest_name_falls_back_to_the_directory_name(self, tmp_path: Path) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        _named(tmp_path / "plugin", "")
        assert list(_roots(tmp_path / "plugin")) == ["plugin"]

    def test_an_unreadable_manifest_names_the_plugin_by_its_directory(self, tmp_path: Path) -> None:
        """An absent or broken manifest is the documented bare-directory case, not a failure."""
        _skill(tmp_path / "plugin" / "skills", "alpha")
        (tmp_path / "plugin" / ".claude-plugin").mkdir(parents=True, exist_ok=True)
        (tmp_path / "plugin" / ".claude-plugin" / "plugin.json").write_text("{not json", encoding="utf-8")
        assert list(_roots(tmp_path / "plugin")) == ["plugin"]

    def test_a_missing_directory_is_refused_with_the_hint(self, tmp_path: Path) -> None:
        with pytest.raises(PluginStagingError, match="path does not exist"):
            _scan(tmp_path / "nowhere")

    def test_an_unset_env_var_is_refused_with_the_hint(self) -> None:
        with pytest.raises(PluginStagingError, match="env var likely unset"):
            _scan("$PROBE_UNSET_PLUGIN_ROOT")

    def test_the_refusal_is_a_task_resolution_error(self) -> None:
        assert issubclass(PluginStagingError, TaskResolutionError)

    def test_the_refusal_names_the_offending_path(self, tmp_path: Path) -> None:
        with pytest.raises(PluginStagingError) as exc:
            _scan(tmp_path / "nowhere")
        assert exc.value.path == "agent.plugins"


class TestValidatePlugins:
    @staticmethod
    def _task(plugins: list[LocalPluginConfig] | None) -> TaskDefinition:
        return TaskDefinition(
            task_id="plugins",
            description="d",
            initial_prompt="p",
            agent=parse_agent_config(type="claude-code", plugins=plugins),
            sandbox=SandboxConfig(driver="tempdir"),
            success_criteria=[{"type": "file_exists", "path": "x", "description": "x"}],  # type: ignore[list-item]
        )

    @staticmethod
    def _skill_task(plugins: list[LocalPluginConfig], skill_name: str) -> TaskDefinition:
        return TaskDefinition(
            task_id="plugins",
            description="d",
            initial_prompt="p",
            agent=parse_agent_config(type="claude-code", plugins=plugins),
            sandbox=SandboxConfig(driver="tempdir"),
            success_criteria=[
                {  # type: ignore[list-item]
                    "type": "skill_triggered",
                    "description": "d",
                    "skill_name": skill_name,
                    "expected_skill": skill_name,
                }
            ],
        )

    @pytest.mark.parametrize("plugins", [None, []])
    def test_no_plugins_is_a_no_op(self, plugins: list[LocalPluginConfig] | None) -> None:
        validate_plugins(self._task(plugins), environ={}, reads=PluginReads())

    def test_a_path_with_no_skill_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(PluginStagingError):
            validate_plugins(self._task([_local(tmp_path)]), environ={}, reads=PluginReads())

    def test_an_ambiguous_plugin_name_fails_resolution(self, tmp_path: Path) -> None:
        _skill(tmp_path / "a" / "plugin" / "skills", "alpha")
        _skill(tmp_path / "b" / "plugin" / "skills", "beta")
        task = self._task([_local(tmp_path / "a" / "plugin"), _local(tmp_path / "b" / "plugin")])
        with pytest.raises(PluginStagingError, match="ambiguous plugin name 'plugin'"):
            validate_plugins(task, environ={}, reads=PluginReads())

    def test_a_skill_triggered_target_the_plugins_offer_passes(self, tmp_path: Path) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        validate_plugins(self._skill_task([_local(tmp_path / "plugin")], "alpha"), environ={}, reads=PluginReads())

    def test_a_skill_triggered_target_the_plugins_do_not_offer_is_refused(self, tmp_path: Path) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        with pytest.raises(PluginStagingError, match=r"skill_triggered names skill\(s\) \['absent'\]"):
            validate_plugins(self._skill_task([_local(tmp_path / "plugin")], "absent"), environ={}, reads=PluginReads())

    def test_an_unexpanded_row_placeholder_is_left_to_its_row(self, tmp_path: Path) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        task = self._skill_task([_local(tmp_path / "plugin")], "${row.skill}")
        validate_plugins(task, environ={}, reads=PluginReads())

    def test_without_plugins_the_target_is_not_checked(self) -> None:
        task = self._task(None).model_copy(
            update={
                "success_criteria": [
                    {"type": "skill_triggered", "description": "d", "skill_name": "x", "expected_skill": "x"}
                ]
            }
        )
        validate_plugins(task, environ={}, reads=PluginReads())


class TestPluginSources:
    def test_it_returns_the_resolved_roots_in_declaration_order(self, tmp_path: Path) -> None:
        _skill(tmp_path / "b" / "skills", "beta")
        _skill(tmp_path / "a" / "skills", "alpha")
        sources = plugin_sources([_local(tmp_path / "b"), _local(tmp_path / "a")], environ={})
        assert sources == [str((tmp_path / "b").resolve()), str((tmp_path / "a").resolve())]

    def test_every_source_is_absolute(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        monkeypatch.chdir(tmp_path)
        assert all(Path(p).is_absolute() for p in plugin_sources([_local("plugin")], environ={}))

    def test_an_env_var_is_expanded(self, tmp_path: Path) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        sources = plugin_sources([_local("$P")], environ={"P": str(tmp_path / "plugin")})
        assert sources == [str((tmp_path / "plugin").resolve())]


class TestSkillDigests:
    """`PluginReads.digests` on a fresh memo, so each call digests the tree again."""

    def test_it_digests_every_skill_by_name(self, tmp_path: Path) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        _skill(tmp_path / "plugin" / "skills", "beta")
        digests = PluginReads().digests(_scan(tmp_path / "plugin"))
        assert sorted(digests) == ["alpha", "beta"]
        assert all(len(d) == 64 for d in digests.values())

    def test_it_is_stable_across_two_calls(self, tmp_path: Path) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        skills = _scan(tmp_path / "plugin")
        assert PluginReads().digests(skills) == PluginReads().digests(skills)

    def test_it_changes_when_a_skill_changes(self, tmp_path: Path) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        skills = _scan(tmp_path / "plugin")
        before = PluginReads().digests(skills)
        (tmp_path / "plugin" / "skills" / "alpha" / "SKILL.md").write_text(
            "---\nname: alpha\ndescription: changed\n---\nnew body\n", encoding="utf-8"
        )
        assert PluginReads().digests(skills) != before

    def test_two_skills_with_the_same_content_digest_alike(self, tmp_path: Path) -> None:
        _skill(tmp_path / "one" / "skills", "alpha")
        _skill(tmp_path / "two" / "skills", "alpha")
        one = PluginReads().digests(_scan(tmp_path / "one"))["alpha"]
        two = PluginReads().digests(_scan(tmp_path / "two"))["alpha"]
        assert one == two

    def test_an_empty_mapping_digests_to_an_empty_mapping(self) -> None:
        assert PluginReads().digests({}) == {}


def test_a_skill_triggered_criterion_is_matched_by_type_not_by_a_string_probe(tmp_path: Path) -> None:
    """The check narrows on the criterion class, so a rename cannot silently disable it."""
    _skill(tmp_path / "plugin" / "skills", "alpha")
    task: Any = TestValidatePlugins._skill_task([_local(tmp_path / "plugin")], "absent")
    assert task.success_criteria[0].type == "skill_triggered"
    with pytest.raises(PluginStagingError):
        validate_plugins(task, environ={}, reads=PluginReads())


class TestAStagingErrorNeverNamesTheExpandedValue:
    """A plugin path may expand from a variable that holds a credential."""

    def test_it_names_the_variable_and_withholds_the_value(self, tmp_path: Path) -> None:
        absent = tmp_path / "sk-ant-TOPSECRET"
        with pytest.raises(PluginStagingError) as exc:
            resolve_plugin_path("$SECRET_HOME/plugins", environ={"SECRET_HOME": str(absent)})
        message = str(exc.value)
        assert "sk-ant-TOPSECRET" not in message
        assert "$SECRET_HOME" in message
        assert "withheld deliberately" in message

    def test_a_path_that_expanded_nothing_reads_as_it_always_did(self, tmp_path: Path) -> None:
        """`expanded` IS the authored spelling here, so there is nothing to withhold."""
        with pytest.raises(PluginStagingError, match="env var likely unset") as exc:
            resolve_plugin_path("$PLUGIN_PATH", environ={})
        assert "'$PLUGIN_PATH' resolved to '$PLUGIN_PATH'" in str(exc.value)

    def test_a_literal_path_that_is_not_there_names_itself(self, tmp_path: Path) -> None:
        with pytest.raises(PluginStagingError, match="path does not exist"):
            resolve_plugin_path(str(tmp_path / "absent"), environ={})

    def test_a_withheld_variable_says_so_rather_than_reading_as_a_typo(self) -> None:
        with pytest.raises(PluginStagingError, match="withheld from task resolution deliberately"):
            resolve_plugin_path("$MY_PLUGIN_TOKEN", environ={})


class TestPluginReads:
    """One compile's memo of the plugin trees: each read once, and the same answer as the readers."""

    @staticmethod
    def _plugin(tmp_path: Path) -> list[LocalPluginConfig]:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        _skill(tmp_path / "plugin" / "skills", "beta")
        return [_local(tmp_path / "plugin")]

    @staticmethod
    def _count(monkeypatch: pytest.MonkeyPatch, name: str) -> list[int]:
        calls = [0]
        original = getattr(plugins_module, name)

        def counting(*args: Any, **kwargs: Any) -> Any:
            calls[0] += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(plugins_module, name, counting)
        return calls

    def test_the_skills_of_a_root_set_are_scanned_once(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        plugins = self._plugin(tmp_path)
        calls = self._count(monkeypatch, "skill_dirs")
        reads = PluginReads()
        first = reads.skills(plugins, environ={})
        assert reads.skills(plugins, environ={}) == first
        assert calls == [1]

    def test_each_skill_is_digested_once(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        skills = scan_plugin_skills(self._plugin(tmp_path), environ={})
        calls = self._count(monkeypatch, "digest_tree")
        reads = PluginReads()
        assert reads.digests(skills) == reads.digests(skills)
        assert calls == [2]

    def test_the_memo_gives_what_the_readers_give(self, tmp_path: Path) -> None:
        plugins = self._plugin(tmp_path)
        reads = PluginReads()
        skills = scan_plugin_skills(plugins, environ={})
        assert reads.skills(plugins, environ={}) == skills
        assert reads.roots(plugins, environ={}) == scan_plugin_roots(plugins, environ={})
        assert reads.digests(skills) == {n: digest_tree(d) for n, d in sorted(skills.items())}

    def test_a_failed_scan_is_not_kept(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "empty").mkdir()
        plugins = [_local(tmp_path / "empty")]
        calls = self._count(monkeypatch, "skill_dirs")
        reads = PluginReads()
        for _ in range(2):
            with pytest.raises(PluginStagingError):
                reads.skills(plugins, environ={})
        assert calls == [2]

    def test_a_result_is_a_copy(self, tmp_path: Path) -> None:
        plugins = self._plugin(tmp_path)
        reads = PluginReads()
        reads.skills(plugins, environ={}).clear()
        assert set(reads.skills(plugins, environ={})) == {"alpha", "beta"}
