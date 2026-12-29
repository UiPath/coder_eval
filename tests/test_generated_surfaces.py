"""R09: the committed JSON Schema, record docs, harness parity table and criteria reference match
``make generate``.

The ladder, with every rule id, has one home: ``tests/lint/README.md``. This module does not restate it.

The parity table is generated from the registry rather than from the record models, so it has
its own entry point (`tools.generate.parity_doc`) and `make generate` runs both. The criteria
reference cases drive `generate.main` and the R09 comparison. The doc-index cases call
``tools.generate.doc_indexes`` directly.
"""

from pathlib import Path
from typing import Literal

import pytest
import yaml
from pydantic import Field

from coder_eval.harness.registry import registry
from coder_eval.schema.inputs.criteria import CommandExecutedCriterion
from coder_eval.schema.inputs.criteria.base import BaseSuccessCriterion, LiveSuccessCriterion
from coder_eval.schema.inputs.enums import CANONICAL_TOOL_NAMES
from coder_eval.schema.inputs.harness_contract import VersionRange
from coder_eval.schema.inputs.task import NORMALIZED_CRITERION_ALIASES, REMOVED_CRITERION_TYPES
from tools.generate import adrs, criteria_doc, doc_indexes, generate, parity_doc
from tools.generate.criteria_doc import UndescribedFieldError, documented_models, render_criteria, tag
from tools.generate.markers import region, replace_between
from tools.workspace import released_kinds, unreleased_packages


pytestmark = pytest.mark.lint

REPO = Path(__file__).resolve().parents[1]
COMMITTED_JSON = REPO / generate.DEFAULT_JSON_DIR
COMMITTED_DOC = REPO / generate.DEFAULT_DOC
COMMITTED_PARITY = REPO / parity_doc.DEFAULT_DOC
COMMITTED_CRITERIA = REPO / criteria_doc.CRITERIA_DOC
COMMITTED_REFERENCE = REPO / generate.TASK_REFERENCE
COMMITTED_DOCS_CRITERIA = REPO / generate.DOCS_CRITERIA
DOCUMENTS = {
    "RECORD_FORMAT.md": COMMITTED_DOC,
    "criteria.md": COMMITTED_CRITERIA,
    "TASK_REFERENCE.md": COMMITTED_REFERENCE,
    "CRITERIA.md": COMMITTED_DOCS_CRITERIA,
}
"""Every generated document, by the name it is written under in a scratch directory."""


def _generated(root: Path) -> dict[str, str]:
    json_dir = root / "json"
    generate.main(json_dir, *(root / name for name in DOCUMENTS))
    files = {path.name: path.read_text(encoding="utf-8") for path in sorted(json_dir.iterdir())}
    return files | {name: (root / name).read_text(encoding="utf-8") for name in DOCUMENTS}


def test_committed_surfaces_match_the_models(tmp_path: Path) -> None:
    fresh = _generated(tmp_path)
    committed = {path.name: path.read_text(encoding="utf-8") for path in sorted(COMMITTED_JSON.iterdir())}
    committed |= {name: path.read_text(encoding="utf-8") for name, path in DOCUMENTS.items()}
    stale = sorted(name for name in fresh | committed if fresh.get(name) != committed.get(name))
    assert stale == [], f"run `make generate`: {', '.join(stale)} disagree(s) with the models"


def test_generating_twice_is_identical(tmp_path: Path) -> None:
    assert _generated(tmp_path / "first") == _generated(tmp_path / "second")


def test_the_task_reference_names_every_task_field() -> None:
    """A guard on the walk: a field the reference missed would be a field no reader finds."""
    from coder_eval.schema.inputs.task import TaskDefinition

    reference = COMMITTED_REFERENCE.read_text(encoding="utf-8")
    missing = [name for name in TaskDefinition.model_fields if f"| `{name}` |" not in reference]
    assert missing == []


def test_a_type_that_changes_a_common_default_shows_it_in_its_own_table() -> None:
    """``reference_comparison`` passes at 0.8, not the common 0.9; its own table must say so."""
    from coder_eval.schema.inputs.criteria import ReferenceComparisonCriterion

    section = render_criteria([ReferenceComparisonCriterion]).split("### `reference_comparison`", 1)[1]
    assert "pass_threshold" in section
    assert "0.8" in section


def test_the_two_criteria_references_are_one_text() -> None:
    assert COMMITTED_DOCS_CRITERIA.read_text(encoding="utf-8") == COMMITTED_CRITERIA.read_text(encoding="utf-8")


def test_every_surface_has_one_schema_file() -> None:
    expected = sorted(generate.schema_filename(surface) for surface in generate.SURFACES)
    assert sorted(path.name for path in COMMITTED_JSON.iterdir()) == expected


def test_the_committed_harness_parity_table_matches_the_registry() -> None:
    fresh = parity_doc.render_harness_parity()
    committed = region(COMMITTED_PARITY.read_text(encoding="utf-8"), parity_doc.START, parity_doc.END)
    assert committed == fresh, f"run `make generate`: {COMMITTED_PARITY.name} disagrees with the registered contracts"


def test_the_parity_table_names_every_released_kind() -> None:
    """A glob-free projection: a kind the registry knows and the page skips would read as absent."""
    page = parity_doc.render_harness_parity()
    assert all(f"| `{kind}` |" in page for kind in released_kinds(registry())), page


def test_the_parity_table_names_no_kind_of_an_unreleased_package() -> None:
    """The page is public, and an internal package is never released (ADR 0002#internal-packages-never-released)."""
    page = parity_doc.render_harness_parity()
    internal = [kind for kind, cls in registry().items() if cls.__module__.split(".")[0] in unreleased_packages()]
    assert bool(internal) is bool(unreleased_packages()), "each unreleased package here registers a kind"
    assert not [kind for kind in internal if f"`{kind}`" in page], page


def test_the_parity_page_lists_the_whole_vocabulary() -> None:
    (line,) = [
        line for line in parity_doc.render_harness_parity().splitlines() if line.startswith("The canonical names: ")
    ]
    assert all(f"`{name}`" in line for name in CANONICAL_TOOL_NAMES)


def test_the_parity_page_keeps_its_hand_written_sections(tmp_path: Path) -> None:
    """What `make generate` calls: only the region between the markers is rewritten."""
    target = tmp_path / "HARNESS_PARITY.md"
    head, tail = "# Run-Limit Parity\n\nhand-written\n\n", "\n## Reproducing\n\nhand-written too\n"
    target.write_text(f"{head}{parity_doc.START}\nstale\n{parity_doc.END}\n{tail}", encoding="utf-8")
    parity_doc.main(target)
    written = target.read_text(encoding="utf-8")
    assert written.startswith(head + parity_doc.START)
    assert written.endswith(parity_doc.END + "\n" + tail)
    assert region(written, parity_doc.START, parity_doc.END) == parity_doc.render_harness_parity()


def test_a_parity_page_without_markers_fails(tmp_path: Path) -> None:
    target = tmp_path / "HARNESS_PARITY.md"
    target.write_text("# Run-Limit Parity\n", encoding="utf-8")
    with pytest.raises(ValueError, match="marker pair"):
        parity_doc.main(target)


def test_a_missing_parity_page_is_named(tmp_path: Path) -> None:
    target = tmp_path / "HARNESS_PARITY.md"
    with pytest.raises(FileNotFoundError, match=r"HARNESS_PARITY\.md"):
        parity_doc.main(target)


@pytest.mark.parametrize(
    ("bounds", "expected"),
    [((None, None), "any"), (("1.2", "2.0"), "[1.2, 2.0)"), (("1.2", None), ">= 1.2"), ((None, "2.0"), "< 2.0")],
    ids=["unbounded", "both", "minimum-only", "below-only"],
)
def test_a_version_range_reads_as_the_window_it_admits(bounds: tuple[str | None, str | None], expected: str) -> None:
    """All four shapes, though no registered contract carries a below-only range today."""
    minimum, below = bounds
    assert parity_doc._range(VersionRange(minimum=minimum, below=below)) == expected


class TestCriteriaReference:
    """The plugin's bundled criteria reference, generated from the criterion models."""

    def test_generated_reference_matches_disk(self) -> None:
        assert COMMITTED_CRITERIA.read_text(encoding="utf-8") == render_criteria(), (
            f"run `make generate`: {criteria_doc.CRITERIA_DOC} disagrees with the criterion models"
        )

    def test_every_criterion_type_appears_in_the_reference(self) -> None:
        rendered = render_criteria()
        for cls in documented_models():
            assert f"### `{tag(cls)}`" in rendered, f"{cls.__name__} is missing from the rendered reference"

    def test_generated_reference_lists_every_accepted_alias(self) -> None:
        rendered = render_criteria()
        assert NORMALIZED_CRITERION_ALIASES or REMOVED_CRITERION_TYPES, "both alias maps are empty; drop this guard"
        for alias, overlay in NORMALIZED_CRITERION_ALIASES.items():
            assert f"`{alias}`" in rendered
            assert f"`{overlay['type']}`" in rendered
        for name, hint in REMOVED_CRITERION_TYPES.items():
            assert f"`{name}`" in rendered
            assert hint.split(".")[0] in rendered

    def test_a_common_field_is_repeated_only_where_a_type_changes_its_default(self) -> None:
        common_section, _, per_criterion = render_criteria().partition("## Criterion types")
        base = BaseSuccessCriterion.model_fields
        changed = {
            tag(cls)
            for cls in documented_models()
            if cls.model_fields["pass_threshold"].default != base["pass_threshold"].default
        }
        assert changed, "no type changes pass_threshold; the rule is untested"
        for section in per_criterion.split("\n### ")[1:]:
            name = section.split("`")[1]
            for field in ("weight", "pass_threshold", "suite_thresholds", "stop_early"):
                assert f"`{field}`" in common_section, f"{field} must be documented once, in Common fields"
                repeated = f"| `{field}` |" in section
                assert repeated == (field == "pass_threshold" and name in changed), (name, field)

    def test_every_criterion_field_has_a_description(self) -> None:
        missing = [
            f"{cls.__name__}.{name}"
            for cls in (*documented_models(), BaseSuccessCriterion, LiveSuccessCriterion)
            for name, info in cls.model_fields.items()
            if name != "type" and not (info.description or "").strip()
        ]
        assert not missing, f"criterion field(s) with no `description=`: {sorted(set(missing))}"

    def test_optional_fields_render_with_descriptions(self) -> None:
        described = " ".join((CommandExecutedCriterion.model_fields["require_success"].description or "").split())
        assert described, "require_success lost its description; this case has no fixture left"
        assert f"| `require_success` | {described.replace('|', chr(92) + '|')} |" in render_criteria()

    def test_render_is_deterministic(self) -> None:
        assert render_criteria() == render_criteria()

    def test_docstringless_criterion_renders(self) -> None:
        class Undocumented(BaseSuccessCriterion):
            type: Literal["undocumented"] = "undocumented"

        Undocumented.__doc__ = None
        rendered = render_criteria([Undocumented])
        assert "### `undocumented`" in rendered
        assert "No fields beyond the common ones." in rendered

    def test_pipe_in_description_is_escaped(self) -> None:
        class Piped(BaseSuccessCriterion):
            """A criterion whose required field description contains a pipe."""

            type: Literal["piped"] = "piped"
            mode: str = Field(description="one of: a | b | c")

        row = next(line for line in render_criteria([Piped]).splitlines() if line.startswith("| `mode`"))
        assert row.count("|") - row.count(r"\|") == 3, row

    def test_write_is_idempotent(self, tmp_path: Path) -> None:
        first = _generated(tmp_path)["criteria.md"]
        assert _generated(tmp_path)["criteria.md"] == first == render_criteria()

    def test_render_carries_no_types_or_defaults(self) -> None:
        rendered = render_criteria()
        assert "PydanticUndefined" not in rendered
        assert "typing.Optional" not in rendered

    def test_drift_is_detected(self, tmp_path: Path) -> None:
        target = tmp_path / "criteria.md"
        target.write_text(render_criteria().replace("### `file_exists`", "### `tampered`"), encoding="utf-8")
        assert target.read_text(encoding="utf-8") != render_criteria()

    def test_an_undescribed_field_fails_loudly(self) -> None:
        class Bare(BaseSuccessCriterion):
            """A criterion with a field nobody described."""

            type: Literal["bare"] = "bare"
            mode: str

        with pytest.raises(UndescribedFieldError, match="mode"):
            render_criteria([Bare])


MKDOCS = REPO / "mkdocs.yml"
DOC_INDEX_FILES = ("mkdocs.yml", "README.md", "docs/index.md", "docs/llms.txt", "docs/tutorials/README.md")
"""What ``doc_indexes.write`` reads and writes, copied to a scratch tree so the repository stays untouched."""
DOC_INDEX_DIRS = ("docs/adr",)
"""The directories whose ``*.md`` files ``doc_indexes.write`` reads, copied the same way."""


def _doc_index_tree(root: Path) -> Path:
    for rel in [
        *DOC_INDEX_FILES,
        *(path.relative_to(REPO).as_posix() for d in DOC_INDEX_DIRS for path in (REPO / d).glob("*.md")),
    ]:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text((REPO / rel).read_text(encoding="utf-8"), encoding="utf-8")
    return root


def test_repo_indexes_match_generated_output() -> None:
    findings = doc_indexes.check(REPO)
    assert not findings, "run `make generate`:\n\n" + "\n\n".join(f"{p}:\n{d}" for p, d in sorted(findings.items()))


def test_every_nav_page_has_a_blurb() -> None:
    assert doc_indexes.missing_blurbs(doc_indexes.load_nav(MKDOCS), doc_indexes.load_blurbs(MKDOCS)) == []


def test_no_orphan_blurbs() -> None:
    assert doc_indexes.orphan_blurbs(doc_indexes.load_nav(MKDOCS), doc_indexes.load_blurbs(MKDOCS)) == []


def test_every_published_doc_is_in_the_nav() -> None:
    assert doc_indexes.docs_missing_from_nav(REPO, doc_indexes.load_nav(MKDOCS)) == []


def test_tutorials_table_matches_nav() -> None:
    drift = doc_indexes.tutorials_table_drift(REPO, doc_indexes.load_nav(MKDOCS))
    assert drift is None, drift


def test_real_mkdocs_yaml_parses_despite_env_tag() -> None:
    assert "!ENV" in MKDOCS.read_text(encoding="utf-8")
    docs = {page.doc for page in doc_indexes.load_nav(MKDOCS)}
    assert {"index.md", "DIALOG_MODE.md", "RECORD_FORMAT.md"} <= docs


def test_nav_loader_does_not_mutate_global_safeloader() -> None:
    doc_indexes.load_nav(MKDOCS)
    with pytest.raises(yaml.YAMLError):
        yaml.safe_load("x: !ENV [A, b]")


def test_python_object_tags_are_still_rejected(tmp_path: Path) -> None:
    hostile = tmp_path / "mkdocs.yml"
    hostile.write_text("nav: !!python/object/apply:os.system ['echo hi']\n", encoding="utf-8")
    with pytest.raises(yaml.constructor.ConstructorError):
        doc_indexes.load_nav(hostile)


@pytest.mark.parametrize(
    ("doc", "route"),
    [
        ("index.md", "/docs"),
        ("USER_GUIDE.md", "/docs/user-guide"),
        ("agents/CLAUDE_CODE.md", "/docs/agents/claude-code"),
        ("tutorials/README.md", "/docs/tutorials"),
    ],
)
def test_route_for_known_shapes(doc: str, route: str) -> None:
    assert doc_indexes.route_for(doc) == route


def test_doc_index_write_is_idempotent(tmp_path: Path) -> None:
    root = _doc_index_tree(tmp_path)
    doc_indexes.write(root)
    first = {rel: (root / rel).read_text(encoding="utf-8") for rel in DOC_INDEX_FILES}
    doc_indexes.write(root)
    assert {rel: (root / rel).read_text(encoding="utf-8") for rel in DOC_INDEX_FILES} == first
    assert doc_indexes.check(root) == {}


def test_missing_marker_raises_clear_error() -> None:
    with pytest.raises(ValueError, match="marker pair"):
        replace_between("no markers here", "<!-- start -->", "<!-- end -->", "body")


def test_doc_index_drift_is_detected(tmp_path: Path) -> None:
    root = _doc_index_tree(tmp_path)
    readme = root / "README.md"
    tampered = readme.read_text(encoding="utf-8").replace("| [User Guide]", "| [Tampered Guide]")
    readme.write_text(tampered, encoding="utf-8")
    assert list(doc_indexes.check(root)) == [str(readme)]


def _adr(adr_dir: Path, name: str, h1: str) -> None:
    adr_dir.mkdir(parents=True, exist_ok=True)
    decision = '- <a id="one"></a>**One.** Text.'
    body = f"## Context\n\nWhy.\n\n## Decision\n\n{decision}\n\n## Alternatives rejected\n\n- **Other.** No.\n\n"
    (adr_dir / name).write_text(f"{h1}\n\n{body}## Consequences\n\n- None.\n", encoding="utf-8")


def test_the_adr_index_lists_every_adr_file(tmp_path: Path) -> None:
    _adr(tmp_path, "0002-b.md", "# 0002. Bee")
    _adr(tmp_path, "0001-a.md", "# 0001. Ay")
    assert adrs.render_index(tmp_path).splitlines() == [
        "| ADR | Title |",
        "|---|---|",
        "| [0001](0001-a.md) | Ay |",
        "| [0002](0002-b.md) | Bee |",
    ]


@pytest.mark.parametrize(
    ("h1", "problem"),
    [
        ("Ay", "is not `# NNNN. Title`"),
        ("# 0002. Ay", "H1 number 0002"),
        ("# 0001. `a | b`", "breaks the index row"),
        ("# 0001.   ", "the H1 title is empty"),
    ],
    ids=["a_missing_h1", "a_wrong_number", "a_pipe", "a_blank_title"],
)
def test_the_adr_index_refuses(tmp_path: Path, h1: str, problem: str) -> None:
    _adr(tmp_path, "0001-a.md", h1)
    with pytest.raises(ValueError, match=f"^0001-a.md: .*{problem}"):
        adrs.render_index(tmp_path)


def test_an_adr_with_no_status_line_is_indexed(tmp_path: Path) -> None:
    _adr(tmp_path, "0001-a.md", "# 0001. Ay")
    assert adrs.render_index(tmp_path).splitlines()[-1] == "| [0001](0001-a.md) | Ay |"


_TEMPLATE = """# 0001. Ay

## Context

Why.

## Decision

- <a id="one"></a>**One.** Text.
- <a id="two"></a>**Two.** Text.

## Alternatives rejected

- **Other.** Reason.

## Consequences

- What follows.
"""
_DECISION = '## Decision\n\n- <a id="one"></a>**One.** Text.\n- <a id="two"></a>**Two.** Text.\n\n'
_TWO = '- <a id="two"></a>**Two.**'


def test_an_adr_in_the_template_has_no_problem() -> None:
    assert adrs.template_problem(_TEMPLATE) is None


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        (_TEMPLATE.replace("\n## Context", "\n- **Status:** accepted\n\n## Context"), "a `- **Key:**` header line"),
        (_TEMPLATE.replace(_DECISION, "").replace("## Context", _DECISION + "## Context"), "the sections are"),
        (_TEMPLATE.replace("## Alternatives rejected\n\n- **Other.** Reason.\n\n", ""), "the sections are"),
        (_TEMPLATE + "\n## Notes\n\nMore.\n", "the sections are"),
        (_TEMPLATE.replace(_TWO, "1. **Two.**"), "a numbered decision"),
        (_TEMPLATE.replace(_TWO, "- **Two.**"), "a decision without an anchor"),
        (_TEMPLATE.replace(_TWO + " Text.", '- <a id="two"></a>Two.'), "a decision without an anchor and a bold name"),
        (_TEMPLATE.replace('id="two"', 'id="one"'), "the anchor one appears twice"),
        (_TEMPLATE.replace('id="two"', 'id="Two_B"'), "a decision without an anchor"),
        (_TEMPLATE.replace(_TWO, f"### A group\n\n{_TWO}"), "a `###` heading"),
        (_TEMPLATE.replace(_TWO, f"#### A group\n\n{_TWO}"), "a heading outside the four sections"),
        (_TEMPLATE + "\n# 0002. A second title\n", "a heading outside the four sections"),
    ],
    ids=[
        "a_status_line",
        "decision_before_context",
        "a_missing_section",
        "an_extra_section",
        "a_numbered_decision",
        "no_anchor",
        "no_bold_name",
        "a_repeated_anchor",
        "a_bad_slug",
        "a_subhead",
        "an_h4",
        "a_second_h1",
    ],
)
def test_an_adr_out_of_the_template_is_named(text: str, problem: str) -> None:
    assert problem in (adrs.template_problem(text) or "")


def test_the_index_refuses_an_adr_out_of_the_template(tmp_path: Path) -> None:
    _adr(tmp_path, "0001-a.md", "# 0001. Ay")
    (tmp_path / "0002-b.md").write_text(
        _TEMPLATE.replace("# 0001. Ay", "# 0002. Bee") + "\n## Notes\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match=r"^0002-b\.md: the sections are"):
        adrs.render_index(tmp_path)


def _decision_of(body: str) -> str:
    return _TEMPLATE.replace("**One.** Text.", f"**One.** {body}")


_ITEM_TOKENS = len(["-", "**One.**"])


@pytest.mark.parametrize(
    ("words", "problem"),
    [
        (adrs.DECISION_WORDS, None),
        (
            adrs.DECISION_WORDS + 1,
            f"the decision one ({adrs.DECISION_WORDS + 1} words) is over {adrs.DECISION_WORDS} words",
        ),
    ],
    ids=["at_the_limit", "one_over"],
)
def test_a_decision_over_the_word_limit_is_named(words: int, problem: str | None) -> None:
    on_item_line = words // 2
    continuation = words - on_item_line - _ITEM_TOKENS
    assert adrs.size_problem(_decision_of("w " * on_item_line + "\n  " + "w " * continuation)) == problem


@pytest.mark.parametrize(
    ("words", "problem"),
    [(adrs.ADR_WORDS, None), (adrs.ADR_WORDS + 1, f"{adrs.ADR_WORDS + 1:,} words, over {adrs.ADR_WORDS:,}")],
    ids=["at_the_limit", "one_over"],
)
def test_an_adr_over_the_word_limit_is_named(words: int, problem: str | None) -> None:
    template_words = len(_TEMPLATE.replace('<a id="one"></a>', "").replace('<a id="two"></a>', "").split())
    context = words // 2
    alternative = words - context - template_words
    text = _TEMPLATE.replace("Why.", "Why. " + "w " * context).replace("Reason.", "Reason. " + "w " * alternative)
    assert adrs.size_problem(text) == problem


_FULL = "w " * (adrs.DECISION_WORDS - _ITEM_TOKENS)
_SPLIT = "w " * (adrs.DECISION_WORDS // 2)


@pytest.mark.parametrize(
    ("body", "named"),
    [
        (f"{_FULL}<br>\n\n  ```yaml\n  a: b\n  ```", False),
        (f"rich<14 {_FULL}rich>=14", True),
        (f"a<b {_SPLIT}\n  {_SPLIT}c>d", True),
    ],
    ids=["a_tag_and_a_fence", "two_comparisons_on_one_line", "two_comparisons_on_two_lines"],
)
def test_a_tag_and_a_fence_are_not_words(body: str, named: bool) -> None:
    assert ("the decision one " in (adrs.size_problem(_decision_of(body)) or "")) is named


def test_the_index_refuses_an_oversize_adr(tmp_path: Path) -> None:
    (tmp_path / "0001-a.md").write_text(_decision_of("w " * adrs.DECISION_WORDS), encoding="utf-8")
    with pytest.raises(ValueError, match=r"^0001-a\.md: .*over"):
        adrs.render_index(tmp_path)


def test_a_heading_and_an_item_inside_a_fence_are_not_counted() -> None:
    fenced = _TEMPLATE.replace(f"{_TWO} Text.\n", f"{_TWO} Text.\n\n```markdown\n## Notes\n3. x\n```\n")
    assert adrs.template_problem(fenced) is None


def test_decision_anchors_reads_the_decision_section_only() -> None:
    text = _TEMPLATE.replace("- What follows.", '- <a id="three"></a>**Three.** Not a decision.')
    assert adrs.decision_anchors(text) == ["one", "two"]


def test_text_after_the_adr_index_is_refused(tmp_path: Path) -> None:
    _adr(tmp_path, "0001-a.md", "# 0001. Ay")
    readme = f"## Index\n\n{adrs.START}\n{adrs.END}\n| a late candidate | why | where |\n"
    with pytest.raises(ValueError, match=r"docs/design/backlog\.md"):
        adrs.render_readme(readme, tmp_path)


def test_a_new_adr_is_drift_until_generated(tmp_path: Path) -> None:
    root = _doc_index_tree(tmp_path)
    _adr(root / "docs/adr", "9999-a-new-decision.md", "# 9999. A new decision")
    assert list(doc_indexes.check(root)) == [str(root / "docs/adr/README.md")]
    doc_indexes.write(root)
    assert doc_indexes.check(root) == {}
    assert "| [9999](9999-a-new-decision.md) | A new decision |" in (root / "docs/adr/README.md").read_text(
        encoding="utf-8"
    )


def test_two_adrs_with_one_number_are_refused(tmp_path: Path) -> None:
    _adr(tmp_path, "0001-a.md", "# 0001. Ay")
    _adr(tmp_path, "0001-b.md", "# 0001. Bee")
    with pytest.raises(ValueError, match=r"0001-a\.md and 0001-b\.md share the number 0001"):
        adrs.render_index(tmp_path)


def test_a_readme_without_the_index_markers_is_refused(tmp_path: Path) -> None:
    _adr(tmp_path, "0001-a.md", "# 0001. Ay")
    with pytest.raises(ValueError, match="marker pair"):
        adrs.render_readme("## Index\n", tmp_path)
