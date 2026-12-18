"""The doc rules: the onboarding surfaces name every harness, documented environment names are
read, whole YAML examples validate, and a user page cites no decision record.

The field reference is generated from the models, so no rule here checks it.
"""

from __future__ import annotations

import ast
import re
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from coder_eval.harness.registry import load_harnesses, settings_models
from coder_eval.schema.inputs.experiment import ExperimentDefinition
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.settings import Settings, environment_names
from tools.generate.adrs import citation_lines
from tools.workspace import EXTENSION_TREES, released_kinds


pytestmark = pytest.mark.lint

REPO = Path(__file__).resolve().parents[1]


def doc_pages(root: Path) -> list[Path]:
    """README and the hand-written and generated pages under ``docs/``, its agents and tutorials."""
    pages = [root / "README.md"]
    for directory in ("docs", "docs/agents", "docs/tutorials"):
        pages.extend(sorted((root / directory).glob("*.md")))
    return pages


def example_pages(root: Path) -> list[Path]:
    """The doc pages and the plugin's Markdown: the files a user copies a YAML block from."""
    return doc_pages(root) + sorted((root / "plugins" / "coder-eval").rglob("*.md"))


def env_pages(root: Path) -> list[Path]:
    """The doc pages and ``action.yml``: the files that tell a user to set a variable."""
    return [*doc_pages(root), root / "action.yml"]


# CE047: every onboarding surface names every harness kind.

AGENT_DISPLAY_NAMES: dict[str, tuple[str, ...]] = {
    "claude-code": ("Claude Code", "claude-code"),
    "codex": ("Codex",),
    "antigravity": ("Antigravity", "Gemini"),
    "opencode": ("OpenCode",),
    "pi": ("Pi",),
    "grok-build": ("Grok",),
    "delegate": ("Delegate",),
}
"""How prose spells each registered kind. Matching is case-insensitive and word-anchored, so
"Pi" does not match "API", and "Gemini" names the antigravity row."""


def roster_kinds() -> list[str]:
    """The released kinds that run a model: the registry minus the agentless kinds and the unreleased ones."""
    return sorted(
        kind for kind, harness in released_kinds(load_harnesses()).items() if not harness.config_model.agentless
    )


def missing_agents_in(text: str, kinds: Iterable[str] | None = None) -> list[str]:
    """The kinds that ``text`` names by none of their spellings."""
    return [
        kind
        for kind in (roster_kinds() if kinds is None else kinds)
        if not any(
            re.search(rf"\b{re.escape(name)}\b", text, re.IGNORECASE) for name in AGENT_DISPLAY_NAMES.get(kind, (kind,))
        )
    ]


def _whole_file(text: str) -> str:
    return text


def _mkdocs_site_description(text: str) -> str:
    match = re.search(r"^site_description:.*?(?=^\S)", text, re.MULTILINE | re.DOTALL)
    return match.group(0) if match else ""


def _pyproject_marketing_text(text: str) -> str:
    project = tomllib.loads(text).get("project", {})
    return project.get("description", "") + "\n" + "\n".join(project.get("keywords", []))


ROSTER_SURFACES: dict[str, tuple[str, Callable[[str], str]]] = {
    "README.md": ("the GitHub landing page", _whole_file),
    "docs/index.md": ("the docs home", _whole_file),
    "docs/comparison.md": ("the 'how it compares' page", _whole_file),
    "docs/llms.txt": ("what an LLM reads about the project", _whole_file),
    "mkdocs.yml": ("the site description", _mkdocs_site_description),
    "pyproject.toml": ("the PyPI description and keywords", _pyproject_marketing_text),
    ".github/pages-stub/index.html": ("the coder-eval.com root stub", _whole_file),
}
"""Surface -> (why it matters, the region of the file that must name every kind)."""


def roster_gaps(texts: Mapping[str, str | None]) -> dict[str, list[str]]:
    """Surface -> the kinds it never names; a surface whose text is None is missing."""
    gaps: dict[str, list[str]] = {}
    for rel, text in texts.items():
        missing = ["<surface missing>"] if text is None else missing_agents_in(ROSTER_SURFACES[rel][1](text))
        if missing:
            gaps[rel] = missing
    return gaps


def roster_failure(gaps: Mapping[str, list[str]]) -> str:
    return "surface(s) that never name a harness kind:\n" + "\n".join(
        f"  {rel} ({ROSTER_SURFACES[rel][0]}): missing {', '.join(kinds)}" for rel, kinds in sorted(gaps.items())
    )


def _surface_text(rel: str) -> str | None:
    path = REPO / rel
    return path.read_text(encoding="utf-8") if path.is_file() else None


class TestCE047AgentRosterParity:
    @pytest.mark.parametrize("rel", sorted(ROSTER_SURFACES))
    def test_every_surface_names_every_builtin_agent(self, rel: str) -> None:
        gaps = roster_gaps({rel: _surface_text(rel)})
        assert not gaps, roster_failure(gaps)

    def test_every_builtin_kind_has_display_names(self) -> None:
        assert sorted(AGENT_DISPLAY_NAMES) == roster_kinds(), "AGENT_DISPLAY_NAMES must key every kind, no more"

    def test_roster_excludes_the_non_harness_kinds(self) -> None:
        agentless = {kind for kind, harness in load_harnesses().items() if harness.config_model.agentless}
        assert agentless, "the registry must hold the agentless kind this case excludes"
        assert roster_kinds()
        assert not agentless & set(roster_kinds())

    @pytest.mark.parametrize("dropped", sorted(AGENT_DISPLAY_NAMES))
    def test_catches_the_opencode_regression(self, dropped: str) -> None:
        text = ", ".join(names[0] for kind, names in AGENT_DISPLAY_NAMES.items() if kind != dropped)
        assert missing_agents_in(f"runs {text} in a sandbox") == [dropped]

    def test_model_name_counts_as_naming_the_antigravity_row(self) -> None:
        assert missing_agents_in("Claude Code, Codex, Gemini, OpenCode, Pi, Grok and Delegate") == []

    def test_short_name_is_not_satisfied_by_a_substring(self) -> None:
        for decoy in ("anthropic models", "see the ci-pipeline.md guide", "the harness copies files", "the API"):
            assert missing_agents_in(decoy, kinds=["pi"]) == ["pi"]
        assert missing_agents_in("runs Pi in a sandbox", kinds=["pi"]) == []
        assert missing_agents_in("… OpenCode, or Pi —", kinds=["pi"]) == []
        assert missing_agents_in("coder-eval[claude-code]", kinds=["claude-code"]) == []

    def test_extractors_narrow_to_the_marketing_region(self) -> None:
        mkdocs = "site_name: X\nsite_description: >-\n  Claude Code and OpenCode\nnav:\n  - Codex: agents/codex.md\n"
        region = _mkdocs_site_description(mkdocs)
        assert "OpenCode" in region
        assert "agents/codex.md" not in region

        pyproject = '[project]\ndescription = "Claude Code"\nkeywords = ["opencode"]\n[tool.x]\nz = "codex"\n'
        region = _pyproject_marketing_text(pyproject)
        assert "Claude Code" in region
        assert "opencode" in region
        assert "[tool.x]" not in region

    def test_a_bad_readme_fails_with_the_missing_kinds(self) -> None:
        gaps = roster_gaps({"README.md": "Evaluate Claude Code with YAML suites.", "docs/index.md": None})
        message = roster_failure(gaps)
        assert "README.md (the GitHub landing page): missing" in message
        assert "docs/index.md" in message
        assert "<surface missing>" in message
        assert "claude-code" not in gaps["README.md"]


# CE027: every documented environment name is read by something.

EXTERNAL_ENV_NAMES: dict[str, str] = {
    "IFS": "the shell's field separator, set by `action.yml`'s read loops",
    "CODE": "`action.yml`'s own exit-code variable",
    "GITHUB_TOKEN": "GitHub Actions' own token",
    "GITHUB_STEP_SUMMARY": "the file GitHub Actions renders as the job summary",
    "GITHUB_OUTPUT": "the file GitHub Actions reads step outputs from",
    "GITHUB_WORKSPACE": "the checkout directory on a GitHub runner",
    "AWS_ACCESS_KEY_ID": "the AWS SDK's own credential",
    "AWS_SECRET_ACCESS_KEY": "the AWS SDK's own credential",
    "AWS_PROFILE": "the AWS SDK's own profile selector",
    "OPENAI_API_KEY": "the OpenAI SDK's own key",
    "DOCKER_HOST": "the docker CLI's daemon address",
    "DOCKER_PLATFORM": "a Makefile variable: the platform `make docker-image` builds for",
    "INSTALL_GROK": "a Makefile variable: `make docker-image INSTALL_GROK=1` installs grok in the image",
    "DELEGATE_SDK_DIR": "a Makefile variable: where `make delegate-sdk` installs the SDK",
    "DELEGATE_SDK_NPM_FLAGS": "a Makefile variable: the npm flags of `make delegate-sdk`",
    "PATH": "the shell's search path",
    "HOME": "the shell's home directory",
    "CI": "set by every CI runner",
    "KEY": "a placeholder in `KEY=VALUE` syntax",
    "NAME": "a placeholder in `NAME=VALUE` syntax",
    "VALUE": "a placeholder in `KEY=VALUE` syntax",
    "SKILL_SOURCE_PATH": "a user variable that a task template expands with `$SKILL_SOURCE_PATH`",
    "PLUGIN_PATH": "a user variable that a task expands with `$PLUGIN_PATH`",
    "TASK_GLOBS": "a user variable in the CI tutorial's workflow",
    "EVALBOARD_LOCAL_RUNS_DIR": "evalboard's runs directory, in the evalboard tutorial",
    "EVALBOARD_EDITION": "evalboard's edition switch, in the evalboard tutorial",
    "RECORD_STREAMS": "the live tests' switch to record a stream, which only a test reads",
}
"""Names other tools or the reader own: coder-eval reads none of them, and a doc may set them."""

_ENV_NAME = r"[A-Z][A-Z0-9_]*[A-Z0-9]"
_ENV_ASSIGNMENT = re.compile(rf"(?<![\w./:\\$-])({_ENV_NAME})=(?!=)")
_ENV_TABLE_ROW = re.compile(r"^\|([^|]*)\|", re.MULTILINE)
_TABLE_ENV_NAME = re.compile(r"`([A-Z][A-Z0-9]*_[A-Z0-9_]*[A-Z0-9])`")


def settings_env_names() -> set[str]:
    """Every environment name ``Settings`` or a registered plugin's settings reads: each field's name and aliases."""
    models = [Settings, *settings_models().values()]
    return {
        name
        for model in models
        for field_name, field in model.model_fields.items()
        for name in environment_names(field_name, field)
    }


def _env_name_of(value: str) -> str | None:
    name = value.split("=", 1)[0]
    return name if re.fullmatch(_ENV_NAME, name) else None


def src_env_literals(*roots: Path) -> set[str]:
    """The environment names the code spells as a string literal, or as the name side of
    ``"NAME=VALUE"``. A literal that is the whole value of ``CONST = "NAME"`` counts only when
    some module reads ``CONST``."""
    names: set[str] = set()
    const_values: dict[str, str] = {}
    reads: set[str] = set()
    for root in roots:
        for path in root.rglob("*.py"):
            if "tests" in path.relative_to(root).parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            definitions: set[int] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign | ast.AnnAssign) and isinstance(node.value, ast.Constant):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    name = _env_name_of(node.value.value) if isinstance(node.value.value, str) else None
                    if name and len(targets) == 1 and isinstance(targets[0], ast.Name):
                        const_values[targets[0].id] = name
                        definitions.add(id(node.value))
                elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                    reads.add(node.id)
                elif isinstance(node, ast.Attribute):
                    reads.add(node.attr)
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and id(node) not in definitions
                    and (name := _env_name_of(node.value))
                ):
                    names.add(name)
    names.update(const_values[ident] for ident in reads & const_values.keys())
    return names


def scan_doc_env_assignments(text: str) -> set[str]:
    """Names assigned as ``NAME=…``, and names in the first cell of a Markdown table row."""
    found = set(_ENV_ASSIGNMENT.findall(text))
    for cell in _ENV_TABLE_ROW.findall(text):
        found.update(_TABLE_ENV_NAME.findall(cell))
    return found


def backed_env_names() -> set[str]:
    return (
        settings_env_names()
        | src_env_literals(REPO / "src", *(REPO / tree for tree in EXTENSION_TREES))
        | set(EXTERNAL_ENV_NAMES)
    )


def find_unbacked_env_vars(pages: Mapping[str, str], backed: set[str]) -> dict[str, list[str]]:
    findings: dict[str, list[str]] = {}
    for rel, text in pages.items():
        unbacked = sorted(name for name in scan_doc_env_assignments(text) if name not in backed)
        if unbacked:
            findings[rel] = unbacked
    return findings


def env_failure(findings: Mapping[str, list[str]]) -> str:
    return (
        "documented environment name(s) that no Settings field or alias, code literal or "
        "EXTERNAL_ENV_NAMES entry backs; Settings ignores an unknown name in silence:\n"
        + "\n".join(f"  {rel}: {', '.join(names)}" for rel, names in sorted(findings.items()))
    )


class TestCE027DocEnvVarParity:
    def test_repo_docs_have_no_unbacked_env_vars(self) -> None:
        pages = {str(path.relative_to(REPO)): path.read_text(encoding="utf-8") for path in env_pages(REPO)}
        findings = find_unbacked_env_vars(pages, backed_env_names())
        assert not findings, env_failure(findings)

    def test_catches_the_coder_eval_api_backend_shadow(self) -> None:
        found = scan_doc_env_assignments("      CODER_EVAL_API_BACKEND=bedrock\n")
        assert "CODER_EVAL_API_BACKEND" in found
        assert "CODER_EVAL_API_BACKEND" not in backed_env_names()

    def test_real_backend_field_is_backed(self) -> None:
        assert "API_BACKEND" in settings_env_names()

    @pytest.mark.parametrize(
        "line",
        [
            "AWS_BEARER_TOKEN_BEDROCK=${{ secrets.BEDROCK_TOKEN }}",
            "[Codex Agent Guide](docs/CODEX_AGENT_GUIDE.md)",
            'pattern: "^API_KEY = \\"\\\\w+\\""',
            "the CODEX_MODEL setting selects the model",
            "X-API_KEY=v",
            "dir/API_THING=v",
            "http://API_HOST=1",
            "path: $API_ROOT=1",
        ],
    )
    def test_non_assignment_shapes_are_not_flagged(self, line: str) -> None:
        backed = backed_env_names()
        assert [name for name in scan_doc_env_assignments(line) if name not in backed] == []

    def test_name_side_of_env_value_literal_counts_as_backed(self, tmp_path: Path) -> None:
        (tmp_path / "m.py").write_text(
            'ENV = "CODER_EVAL_FLAG"\nargs = ["--env", f"{ENV}=1", "OTHER_FLAG=1"]\n', encoding="utf-8"
        )
        assert {"CODER_EVAL_FLAG", "OTHER_FLAG"} <= src_env_literals(tmp_path)

    def test_a_constant_is_backed_only_when_something_reads_it(self, tmp_path: Path) -> None:
        (tmp_path / "defs.py").write_text(
            'READ_ENV = "CODER_EVAL_READ"\nUNREAD_ENV = "CODER_EVAL_UNREAD"\n', encoding="utf-8"
        )
        (tmp_path / "use.py").write_text("import os\nx = os.environ.get(READ_ENV)\n", encoding="utf-8")
        names = src_env_literals(tmp_path)
        assert "CODER_EVAL_READ" in names
        assert "CODER_EVAL_UNREAD" not in names

    def test_src_scan_requires_a_real_consumer_not_any_literal(self, tmp_path: Path) -> None:
        (tmp_path / "m.py").write_text(
            'CONST = "CODER_EVAL_BOGUS"\nx = os.getenv("CODER_EVAL_REAL")\n', encoding="utf-8"
        )
        names = src_env_literals(tmp_path)
        assert "CODER_EVAL_REAL" in names
        assert "CODER_EVAL_BOGUS" not in names

    def test_a_bad_page_fails_with_the_unbacked_names(self) -> None:
        page = "Set `CODER_EVAL_TURBO=1`.\n\n| Variable | Use |\n| --- | --- |\n| `CODER_EVAL_WARP` | x |\n"
        findings = find_unbacked_env_vars({"docs/BAD.md": page}, backed_env_names())
        assert "docs/BAD.md: CODER_EVAL_TURBO, CODER_EVAL_WARP" in env_failure(findings)


# CE027, the other way: the environment table lists every built-in harness's settings.

USER_GUIDE = "docs/USER_GUIDE.md"
_ENV_TABLE_SECTION = re.compile(r"^## Environment Variables\n(.*?)(?=^## |\Z)", re.MULTILINE | re.DOTALL)


def builtin_settings_env_names() -> set[str]:
    """Every environment name the settings of a harness under ``harnesses/`` read; a vendor guide lists its own."""
    builtin = {path.name for path in (REPO / "harnesses").iterdir() if path.is_dir()}
    return {
        name
        for model in settings_models().values()
        if model.__module__.split(".")[0] in builtin
        for field_name, field in model.model_fields.items()
        for name in environment_names(field_name, field)
    }


def env_table_names(text: str) -> set[str]:
    """The names in the first cell of each row of the page's ``## Environment Variables`` table."""
    section = _ENV_TABLE_SECTION.search(text)
    cells = _ENV_TABLE_ROW.findall(section.group(1)) if section else []
    return {name for cell in cells for name in _TABLE_ENV_NAME.findall(cell)}


def env_table_failure(missing: Iterable[str]) -> str:
    return f"{USER_GUIDE}'s environment table has no row for the harness setting(s): {', '.join(sorted(missing))}"


class TestCE027EnvTableListsEveryHarnessSetting:
    def test_the_user_guide_table_lists_every_builtin_harness_setting(self) -> None:
        missing = builtin_settings_env_names() - env_table_names((REPO / USER_GUIDE).read_text(encoding="utf-8"))
        assert not missing, env_table_failure(missing)

    def test_the_claude_code_sandbox_names_are_harness_settings(self) -> None:
        assert {"IS_SANDBOX", "CLAUDE_CODE_BUBBLEWRAP"} <= builtin_settings_env_names()

    def test_a_table_without_a_row_fails_with_the_missing_name(self) -> None:
        page = (
            "## Environment Variables\n\n| Variable | Use |\n| --- | --- |\n| `IS_SANDBOX` | x |\n\n"
            "## Next\n\n| `CODEX_MODEL` | x |\n"
        )
        missing = {"IS_SANDBOX", "CODEX_MODEL"} - env_table_names(page)
        assert env_table_failure(missing).endswith(": CODEX_MODEL")


# CE029: whole YAML examples validate.

SKIP_MARKER = "<!-- lint-skip: doc-yaml -->"
_YAML_INFO_STRINGS = frozenset({"yaml", "yml"})
_SCHEMATIC = "..."


@dataclass(frozen=True)
class YamlBlock:
    path: Path
    line: int
    text: str
    skip_marked: bool


def _has_skip_marker(lines: list[str], fence_index: int) -> bool:
    j = fence_index - 1
    while j >= 0 and not lines[j].strip():
        j -= 1
    return j >= 0 and lines[j].strip() == SKIP_MARKER


def extract_yaml_blocks(path: Path, text: str) -> list[YamlBlock]:
    """Every fenced yaml or yml block; a fence closes only on its own backtick run."""
    blocks: list[YamlBlock] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        ticks = len(stripped) - len(stripped.lstrip("`"))
        info = stripped[ticks:].strip().lower().split()
        if ticks < 3 or not info or info[0] not in _YAML_INFO_STRINGS:
            i += 1
            continue
        start, body = i, []
        i += 1
        while i < len(lines) and not (lines[i].strip().startswith("`" * ticks) and not lines[i].strip()[ticks:]):
            body.append(lines[i])
            i += 1
        blocks.append(YamlBlock(path, start + 1, "\n".join(body), _has_skip_marker(lines, start)))
        i += 1
    return blocks


def is_schematic(data: Any) -> bool:
    """True when the block writes the ``...`` placeholder anywhere (``agent: { ... }``)."""
    if isinstance(data, dict):
        return any(key == _SCHEMATIC or is_schematic(value) for key, value in data.items())
    if isinstance(data, list):
        return any(is_schematic(value) for value in data)
    return data == _SCHEMATIC


def classify(data: Any) -> str | None:
    if not isinstance(data, dict):
        return None
    if "task_id" in data:
        return "task"
    if "experiment_id" in data:
        return "experiment"
    return None


def validate_block(block: YamlBlock) -> str | None:
    """The first validation error of a whole task or experiment block, or None."""
    if block.skip_marked:
        return None
    try:
        data = yaml.safe_load(block.text)
    except yaml.YAMLError:
        return None
    kind = classify(data)
    if kind is None or is_schematic(data):
        return None
    load_harnesses()
    model = TaskDefinition if kind == "task" else ExperimentDefinition
    try:
        model.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        location = ".".join(str(part) for part in first["loc"])
        return f"line {block.line} ({kind}): {location}: {first['msg']}"
    return None


def find_invalid_doc_examples(paths: Iterable[Path]) -> dict[str, list[str]]:
    findings: dict[str, list[str]] = {}
    for path in paths:
        blocks = extract_yaml_blocks(path, path.read_text(encoding="utf-8"))
        errors = [error for block in blocks if (error := validate_block(block)) is not None]
        if errors:
            findings[str(path.relative_to(REPO))] = errors
    return findings


class TestCE029DocYamlExamples:
    _VALID_TASK = """```yaml
task_id: "demo"
description: "A demo task"
initial_prompt: "Write hello.py"
success_criteria:
  - type: "file_exists"
    path: "hello.py"
    description: "hello.py exists"
```
"""

    @staticmethod
    def _check(text: str) -> str | None:
        blocks = extract_yaml_blocks(Path("doc.md"), text)
        assert len(blocks) == 1, f"expected exactly one yaml block, got {len(blocks)}"
        return validate_block(blocks[0])

    def test_repo_doc_examples_validate(self) -> None:
        findings = find_invalid_doc_examples(example_pages(REPO))
        assert not findings, (
            f"whole YAML example(s) that do not validate; fix them, or mark a deliberate one with {SKIP_MARKER}:\n"
            + "\n".join(f"  {rel}:\n    " + "\n    ".join(errors) for rel, errors in sorted(findings.items()))
        )

    def test_valid_task_block_passes(self) -> None:
        assert self._check(self._VALID_TASK) is None

    def test_catches_the_prompt_mutations_regression(self) -> None:
        finding = self._check(
            """```yaml
experiment_id: prompt-phrasing
description: "Terse vs. detailed"
variants:
  - variant_id: terse
  - variant_id: detailed
    prompt_mutations:
      - type: suffix
        text: "Think step by step."
```
"""
        )
        assert finding is not None
        assert "prompt_mutations" in finding

    def test_schematic_placeholder_blocks_are_skipped(self) -> None:
        block = '```yaml\ntask_id: "my_task"\ninitial_prompt: "Instructions..."\nagent: { ... }\n```\n'
        assert self._check(block) is None

    def test_fragment_blocks_are_not_validated(self) -> None:
        assert self._check('```yaml\nsuccess_criteria:\n  - type: "file_exists"\n    path: "app.py"\n```\n') is None

    def test_lint_skip_marker_is_honored(self) -> None:
        broken = self._VALID_TASK.replace('  - type: "file_exists"', "  - type: no_such_criterion")
        assert self._check(broken) is not None, "control: the block must fail without the marker"
        assert self._check(f"{SKIP_MARKER}\n\n{broken}") is None

    def test_non_yaml_fences_are_ignored(self) -> None:
        text = '```json\n{"task_id": 1}\n```\n\n```bash\ncoder-eval run\n```\n'
        assert extract_yaml_blocks(Path("doc.md"), text) == []

    def test_info_string_attributes_are_still_captured(self) -> None:
        assert len(extract_yaml_blocks(Path("doc.md"), '```yaml title="task.yaml"\ntask_id: 1\n```\n')) == 1

    def test_valid_experiment_block_passes(self) -> None:
        block = """```yaml
experiment_id: demo-experiment
description: "A demo experiment"
variants:
  - variant_id: baseline
  - variant_id: treatment
    agent:
      model: claude-sonnet-4-6
```
"""
        assert self._check(block) is None

    def test_a_bad_task_block_fails_with_the_field(self) -> None:
        finding = self._check(self._VALID_TASK.replace("initial_prompt", "inital_prompt"))
        assert finding is not None
        assert finding.startswith("line 1 (task): ")
        assert "inital_prompt" in finding or "initial_prompt" in finding


# ADR 0001#user-docs-keep-their: a user page cites no decision record.


def citation_failure(findings: Mapping[str, list[int]]) -> str:
    return "user page(s) that cite an ADR or an architecture section; state the fact, not its record:\n" + "\n".join(
        f"  {rel}: {', '.join(map(str, lines))}" for rel, lines in sorted(findings.items())
    )


class TestUserPagesCiteNoDecision:
    def test_no_user_page_cites_a_decision_record(self) -> None:
        findings = {
            str(path.relative_to(REPO)): lines
            for path in example_pages(REPO)
            if (lines := citation_lines(path.read_text(encoding="utf-8")))
        }
        assert not findings, citation_failure(findings)

    def test_a_link_and_a_bare_citation_are_named(self) -> None:
        page = "See [the decision](../adr/" + "0018-x.md#y).\n\nAs (ADR " + "0009#z) says.\n"
        assert citation_lines(page) == [1, 3]

    def test_an_architecture_citation_is_named(self) -> None:
        page = "See arch" + "#y.\n\nSee [z](../design/architecture.md" + "#w).\n"
        assert citation_lines(page) == [1, 3]

    def test_a_wrapped_citation_is_named_on_its_first_line(self) -> None:
        assert citation_lines("x (ADR\n" + "0018#y) z\n") == [1]

    def test_the_decision_log_directory_link_is_not_a_citation(self) -> None:
        page = "[`docs/adr/`](https://github.com/UiPath/coder_eval/tree/main/docs/adr), the decision log\n"
        assert citation_lines(page) == []
