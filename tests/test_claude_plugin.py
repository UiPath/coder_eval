"""The Claude Code plugin at ``plugins/coder-eval/``: valid, self-contained, and on the current records.

``claude plugin validate`` checks the manifests but not skill frontmatter, and an installed plugin
is copied without this repository, so these cases stand between a typo'd key and
a skill that never triggers, and between a skill and a path that does not exist once installed.
The activation-template cases load the template through ``resolve/load.py`` and the dataset
expansion, and read the metric keys off the real ``skill_triggered`` aggregate. The rest check
that a skill names a 0.12.7 record only beside ``coder-eval migrate``, that the plugin holds no
Python, that its version is the package's, and that the marketplace points at it.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

from coder_eval.grading.suite import aggregate
from coder_eval.resolve.dataset import expand_dataset
from coder_eval.resolve.load import load_task
from coder_eval.schema.inputs.criteria import SkillTriggeredCriterion
from tests.unit.grading.test_suite import labelled


REPO = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO / "plugins" / "coder-eval"
TEMPLATES = PLUGIN_ROOT / "reference" / "templates"
PLUGIN_SKILLS = sorted(PLUGIN_ROOT.glob("skills/*/SKILL.md"))
PLUGIN_TEXT_FILES = sorted(
    path
    for path in PLUGIN_ROOT.rglob("*")
    if path.is_file() and path.suffix in {".md", ".yaml", ".yml", ".json", ".jsonl"}
)
SKILLS_REQUIRING_THE_CLI = {"init", "check-skill", "task"}
"""Skills that shell out to ``coder-eval`` and so preflight ``coder-eval --version``."""

SKILL_DISABLE_MODEL_INVOCATION = {
    "analyze": False,
    "ci": True,
    "init": True,
    "lint-tasks": False,
    "check-skill": False,
    "task": False,
}
"""Scaffolding a directory or writing a CI workflow is never done unprompted."""

REPO_PATH_TOKENS = ("docs/", "src/", ".claude/shared/", ".claude/commands/", "uv run", "../")
"""Paths into this repository, which an installed plugin does not have."""

LEGACY_RECORDS = ("variant.json", "experiment.json", "suite.json")

SKILL_DOC_SURFACES = ("plugins/coder-eval/README.md", "docs/PLUGIN.md", "README.md")
"""The surfaces that name every shipped skill and state the count. ``CLAUDE.md`` lists no skill."""

COUNT_WORDS = {2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight"}

SKILL_LISTING_BUDGET_CHARS = 1_600
"""A ceiling on the sum of the skills' descriptions; raising it is a reviewed decision."""


def skill_frontmatter(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{path} does not open with a YAML frontmatter fence"
    end = text.find("\n---\n", 3)
    assert end != -1, f"{path} never closes its frontmatter fence"
    return yaml.safe_load(text[4:end])


def activation_template() -> Any:
    return load_task(TEMPLATES / "activation.yaml", environ={"SKILL_SOURCE_PATH": "/skills"}).task


class TestPluginArtifacts:
    def test_activation_template_expands_to_one_task_per_row(self) -> None:
        rows = expand_dataset(activation_template(), TEMPLATES)
        assert len(rows) == 6
        expected = sorted(
            c.expected_skill for row in rows for c in row.success_criteria if isinstance(c, SkillTriggeredCriterion)
        )
        assert expected == ["", "", "", "my-skill", "my-skill", "my-skill"]
        for row in rows:
            assert row.initial_prompt, f"{row.task_id} has no prompt"
            assert "${row." not in row.initial_prompt, f"unsubstituted row placeholder in {row.task_id}"

    def test_activation_template_thresholds_use_real_metric_keys(self) -> None:
        criterion = activation_template().success_criteria[0]
        assert isinstance(criterion, SkillTriggeredCriterion)
        assert criterion.suite_thresholds, "the template must gate the suite on classification metrics"
        agg = aggregate(criterion, [labelled(criterion, "yes", "yes"), labelled(criterion, "no", "no")])
        assert agg is not None
        for metric in criterion.suite_thresholds:
            assert metric in agg.metrics, f"suite_thresholds names {metric!r}; available: {sorted(agg.metrics)}"

    def test_activation_template_makes_the_skill_reachable(self) -> None:
        agent = activation_template().agent
        assert agent is not None
        assert agent.plugins, "the template must declare agent.plugins, or every positive row scores 0"
        raw = yaml.safe_load((TEMPLATES / "activation.yaml").read_text(encoding="utf-8"))
        paths = [plugin["path"] for plugin in raw["agent"]["plugins"]]
        assert any("$" in path for path in paths), f"plugin path(s) {paths} should come from an environment variable"

    def test_activation_rows_have_both_polarities(self) -> None:
        rows = expand_dataset(activation_template(), TEMPLATES)
        labels = {
            c.expected_skill for row in rows for c in row.success_criteria if isinstance(c, SkillTriggeredCriterion)
        }
        assert any(labels), "no positive rows: recall would be undefined"
        assert "" in labels, "no distractor rows: precision is 1.0 by definition"

    @pytest.mark.parametrize("skill", PLUGIN_SKILLS, ids=[path.parent.name for path in PLUGIN_SKILLS])
    def test_skill_md_frontmatter_is_valid(self, skill: Path) -> None:
        supported = {"description", "when_to_use", "disable-model-invocation", "allowed-tools", "disallowed-tools"}
        meta = skill_frontmatter(skill)
        assert not set(meta) - supported, f"{skill}: frontmatter keys outside {sorted(supported)}"
        assert isinstance(meta.get("description"), str)
        assert meta["description"].strip()
        tools = meta.get("allowed-tools")
        if tools is not None:
            assert isinstance(tools, list)
            assert all(isinstance(tool, str) and "(" not in tool for tool in tools), f"{skill}: bare tool names only"

    @pytest.mark.parametrize("skill", PLUGIN_SKILLS, ids=[path.parent.name for path in PLUGIN_SKILLS])
    def test_cli_driving_skills_preflight_the_version_check(self, skill: Path) -> None:
        has_check = "coder-eval --version" in skill.read_text(encoding="utf-8")
        assert has_check is (skill.parent.name in SKILLS_REQUIRING_THE_CLI), skill

    @pytest.mark.parametrize("skill", PLUGIN_SKILLS, ids=[path.parent.name for path in PLUGIN_SKILLS])
    def test_model_invocation_flags_match_the_design(self, skill: Path) -> None:
        name = skill.parent.name
        assert name in SKILL_DISABLE_MODEL_INVOCATION, f"{name} is a new skill: declare its invocation mode"
        assert skill_frontmatter(skill).get("disable-model-invocation", False) is SKILL_DISABLE_MODEL_INVOCATION[name]

    def test_every_declared_skill_ships(self) -> None:
        on_disk = {path.parent.name for path in PLUGIN_SKILLS}
        assert not set(SKILL_DISABLE_MODEL_INVOCATION) - on_disk

    @pytest.mark.parametrize(
        "path", PLUGIN_TEXT_FILES, ids=[str(path.relative_to(PLUGIN_ROOT)) for path in PLUGIN_TEXT_FILES]
    )
    def test_bundled_files_reference_no_repo_paths(self, path: Path) -> None:
        text = path.read_text(encoding="utf-8")
        assert not [token for token in REPO_PATH_TOKENS if token in text], path

    def test_skill_listing_budget_is_bounded(self) -> None:
        """Claude Code's skill listing budget is shared with every skill the user installed."""
        per_skill = {
            path.parent.name: len(skill_frontmatter(path).get("description") or "")
            + len(skill_frontmatter(path).get("when_to_use") or "")
            for path in PLUGIN_SKILLS
        }
        assert sum(per_skill.values()) <= SKILL_LISTING_BUDGET_CHARS, sorted(per_skill.items())

    @pytest.mark.parametrize("skill", PLUGIN_SKILLS, ids=[path.parent.name for path in PLUGIN_SKILLS])
    def test_skill_docs_surfaces_list_every_skill(self, skill: Path) -> None:
        name = f"/coder-eval:{skill.parent.name}"
        missing = [s for s in SKILL_DOC_SURFACES if name not in (REPO / s).read_text(encoding="utf-8")]
        assert not missing, f"{name} is not documented in {missing}"

    def test_skill_docs_surfaces_state_the_right_count(self) -> None:
        """Each surface states the count as "<word> skills", "<word> slash commands" or "The other
        <word>" (the model-invokable subset); a wrong word is a stale count."""
        count = len(PLUGIN_SKILLS)
        auto = count - sum(SKILL_DISABLE_MODEL_INVOCATION.values())
        assert count in COUNT_WORDS, "extend COUNT_WORDS to cover the new count"
        assert auto in COUNT_WORDS, "extend COUNT_WORDS to cover the new count"
        offenders: list[str] = []
        for surface in SKILL_DOC_SURFACES:
            text = (REPO / surface).read_text(encoding="utf-8")
            offenders += [
                f"{surface}: '{word} {noun}'"
                for number, word in COUNT_WORDS.items()
                if number != count
                for noun in ("skills", "slash commands")
                if f"{word} {noun}" in text
            ]
            offenders += [
                f"{surface}: 'The other {word}'"
                for number, word in COUNT_WORDS.items()
                if number != auto and f"The other {word}" in text
            ]
        assert not offenders, f"there are {count} shipped skills; update the prose: {offenders}"

    @pytest.mark.parametrize("name", ["lint-tasks", "analyze"])
    def test_a_skill_that_reads_untrusted_files_is_read_only(self, name: str) -> None:
        meta = skill_frontmatter(PLUGIN_ROOT / "skills" / name / "SKILL.md")
        allowed = set(meta.get("allowed-tools") or [])
        assert allowed, "an absent allowed-tools is the weakest state, not the strongest"
        assert allowed <= {"Read", "Glob", "Grep"}

    def test_lint_tasks_disallows_every_writing_tool(self) -> None:
        meta = skill_frontmatter(PLUGIN_ROOT / "skills" / "lint-tasks" / "SKILL.md")
        assert {"Write", "Edit", "NotebookEdit"} <= set(meta.get("disallowed-tools") or [])

    def test_lint_tasks_read_only_rule_survives_the_next_turn(self) -> None:
        text = " ".join((PLUGIN_ROOT / "skills" / "lint-tasks" / "SKILL.md").read_text(encoding="utf-8").split())
        assert "Never modify a file" in text
        assert "standing, not per-turn" in text

    def test_lint_tasks_does_not_flag_the_shipped_activation_template(self) -> None:
        text = (PLUGIN_ROOT / "skills" / "lint-tasks" / "SKILL.md").read_text(encoding="utf-8")
        for token in ("dataset:", "skill_triggered", "classification_match", "suite_thresholds", "do not apply"):
            assert token in text, token
        template = yaml.safe_load((TEMPLATES / "activation.yaml").read_text(encoding="utf-8"))
        assert template.get("dataset")
        assert {c.get("type") for c in template["success_criteria"]} & {"skill_triggered", "classification_match"}
        assert any(c.get("suite_thresholds") for c in template["success_criteria"])


class TestThePlugin:
    @pytest.mark.parametrize(
        "path", PLUGIN_TEXT_FILES, ids=[str(path.relative_to(PLUGIN_ROOT)) for path in PLUGIN_TEXT_FILES]
    )
    def test_no_skill_names_a_legacy_record(self, path: Path) -> None:
        """A 0.12.7 record name appears only in a paragraph about ``coder-eval migrate``."""
        for paragraph in path.read_text(encoding="utf-8").split("\n\n"):
            if any(record in paragraph for record in LEGACY_RECORDS):
                assert "coder-eval migrate" in paragraph, f"{path}: {paragraph}"

    def test_the_plugin_holds_no_python(self) -> None:
        assert not list(PLUGIN_ROOT.rglob("*.py")), "make test, ruff and pyright must have nothing to sweep here"

    def test_plugin_version_is_the_package_version(self) -> None:
        manifest = json.loads((PLUGIN_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        assert manifest["version"] == project["version"]

    def test_marketplace_source_is_the_plugin_directory(self) -> None:
        marketplace = json.loads((REPO / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        (plugin,) = marketplace["plugins"]
        assert (REPO / plugin["source"]).resolve() == PLUGIN_ROOT


def test_no_workspace_member_glob_covers_the_plugin() -> None:
    """The plugin holds no ``pyproject.toml``, and uv refuses a member without one."""
    members = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["uv"]["workspace"]["members"]
    relative = PLUGIN_ROOT.relative_to(REPO)
    assert not [glob for glob in members if relative.match(glob)]
