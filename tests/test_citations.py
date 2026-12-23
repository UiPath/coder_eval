"""R11 (a ``noqa`` for an R rule names a reason and an ADR) and the check that every citation of an
ADR, a decision or an architecture anchor has a target.

The lint ladder, with every rule id, has one home: ``tests/lint/README.md``. This module does not restate it.
"""

import re
import subprocess
from pathlib import Path

import pytest

from tests.lint.runner import comment_lines, r11_problem
from tools.generate import adrs
from tools.generate.adrs import GIT
from tools.workspace import EXTENSION_TREES


pytestmark = pytest.mark.lint

REPO = Path(__file__).resolve().parents[1]
SCANNED = ("src", "tests", *EXTENSION_TREES)


def r11_violations(repo_root: Path) -> list[str]:
    failures: list[str] = []
    for top in SCANNED:
        for path in sorted((repo_root / top).rglob("*.py")):
            rel = path.relative_to(repo_root).as_posix()
            for lineno, comment in comment_lines(path.read_text(encoding="utf-8")).items():
                problem = r11_problem(comment)
                if problem:
                    failures.append(f"{rel}:{lineno}: {comment.strip()} ({problem})")
    return failures


def test_r11_tree() -> None:
    assert r11_violations(REPO) == []


@pytest.mark.parametrize(
    ("comment", "problem"),
    [
        ("# noqa: R11 reason: the SDK owns the loop docs/adr/" + "0001", None),
        ("# noqa: R11", "missing reason: and docs/adr/NNNN"),
        ("# noqa: R11 reason: x", "missing docs/adr/NNNN"),
        ("# noqa: R11 docs/adr/" + "0001", "missing reason:"),
        ("# noqa: E501", None),
        ("# a comment that says R11 without noqa", None),
    ],
)
def test_r11_line(comment: str, problem: str | None) -> None:
    assert r11_problem(comment) == problem


def test_r11_ignores_strings(tmp_path: Path) -> None:
    root = tmp_path
    (root / "src").mkdir()
    (root / "tests").mkdir()
    (root / "src" / "a.py").write_text('s = "# noqa: R11"\n', encoding="utf-8")
    (root / "tests" / "b.py").write_text("x = 1  # noqa: R11\n", encoding="utf-8")
    assert r11_violations(root) == ["tests/b.py:1: # noqa: R11 (missing reason: and docs/adr/NNNN)"]


def test_every_cited_adr_exists() -> None:
    assert adrs.dangling_citations(REPO) == []


def _cited_repo(root: Path, files: dict[str, str]) -> Path:
    subprocess.run([GIT, "init", "-q", root.as_posix()], check=True, timeout=30)
    adr_dir = root / "docs" / "adr"
    adr_dir.mkdir(parents=True)
    decisions = '## Decision\n\n- <a id="one"></a>**One.** A.\n- <a id="two"></a>**Two.** B.\n'
    (adr_dir / "0001-a.md").write_text(f"# 0001. A\n\n## Context\n\nWhy.\n\n{decisions}", encoding="utf-8")
    (root / "docs" / "design").mkdir()
    (root / "docs" / "design" / "architecture.md").write_text('<a id="records"></a>\n', encoding="utf-8")
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    subprocess.run([GIT, "-C", root.as_posix(), "add", "-A"], check=True, timeout=30)
    return root


def test_a_dangling_citation_is_named(tmp_path: Path) -> None:
    """The bad numbers are built here, so this file holds no citation the repository check reads."""
    missing = "ADR " + "9999"
    arch = "arch" + "#"
    root = _cited_repo(
        tmp_path,
        {
            "src/x.py": f"x = 1\n# see {missing}\n",
            "docs/y.md": "ADRs " + "0001 and " + "9998" + "\n",
            "docs/z.md": "Rationale: docs/adr/" + "9997-gone.md\n",
            "CHANGELOG.md": f"{missing}\n",
            "fixtures/a.md": f"{missing}\n",
            "tests/data.jsonl": f'{{"text": "{missing}"}}\n',
            "src/ok.py": f"# ADR {'0001'}, {arch}records\n",
            "docs/w.md": f"see {arch}missing-anchor and [it](../design/architecture.md{arch[-1]}gone)\n",
        },
    )
    (root / "src" / "untracked.py").write_text(f"# {missing}\n", encoding="utf-8")
    assert adrs.dangling_citations(root) == [
        f"docs/w.md:1: cites {arch}gone, which has no anchor",
        f"docs/w.md:1: cites {arch}missing-anchor, which has no anchor",
        *(
            f"{where}: cites ADR {number}, which has no file"
            for where, number in (("docs/y.md:1", "9998"), ("docs/z.md:1", "9997"), ("src/x.py:2", "9999"))
        ),
    ]


def test_a_file_that_is_not_utf8_is_skipped(tmp_path: Path) -> None:
    root = _cited_repo(tmp_path, {})
    (root / "src").mkdir()
    (root / "src" / "blob.bin").write_bytes(b"ADR " + b"9999 \xff")
    subprocess.run([GIT, "-C", root.as_posix(), "add", "-A"], check=True, timeout=30)
    assert adrs.dangling_citations(root) == []


ADR_LINK = "docs/adr/" + "0001-a.md"


def test_a_missing_decision_anchor_is_named(tmp_path: Path) -> None:
    """The cited anchors are built here, so this file holds no citation the repository check reads."""
    adr = "ADR " + "0001"
    path = "docs/adr/" + "0001-a.md"
    root = _cited_repo(
        tmp_path,
        {
            "docs/ok.md": f"{adr}#one, [{adr}#two](../{path}#two) and {path}#one\n",
            "docs/bad.md": f"{adr}#three\n[{'0001'}#nope](../{path[5:]}#nope)\n",
            "docs/wrap.md": f"x ADR\n  {'0001'}#four\n",
        },
    )
    assert adrs.dangling_citations(root) == [
        f"docs/bad.md:1: cites {adr}#three, which has no anchor",
        f"docs/bad.md:2: cites {adr}#nope, which has no anchor",
        f"docs/wrap.md:1: cites {adr}#four, which has no anchor",
    ]


def test_a_citation_by_number_is_refused(tmp_path: Path) -> None:
    """The numbered phrases are built here, so this file holds none that the repository check reads."""
    decision = "deci" + "sion"
    section, item = "\u00a7", "arch" + "#records,"
    arch_md = "architecture" + ".md"
    root = _cited_repo(
        tmp_path,
        {
            "docs/a.md": f"ADR {'0001'} {decision} 1\na bare {decision} 2\n{decision}s 1 and 2\n"
            f"the {decision}\n  3 wraps\n",
            "docs/b.md": f"arch {section}4\ncontract {section}0\n{item} item 3\n{item} rule 2\n",
            "docs/c.md": f"`docs/design/{arch_md}` {section}4\n{item} items 1 and 2\n{arch_md}#records, item 2\n"
            f"[x](../design/{arch_md}#records), item 2\nsee {item[:-1]}.3\n",
            "docs/d.md": f"a bare {section}4 of a third-party text\n",
            "docs/e.md": f"{decision.title()} 10 of a plan\narchitecture {section}4\n",
        },
    )
    assert adrs.dangling_citations(root) == [
        f"docs/{name}.md:{n}: cites by number; cite the anchor"
        for name, count in (("a", 4), ("b", 4), ("c", 5), ("e", 2))
        for n in range(1, count + 1)
    ]


def test_a_list_item_after_the_word_is_not_a_citation(tmp_path: Path) -> None:
    decision = "deci" + "sion"
    root = _cited_repo(tmp_path, {"docs/a.md": f"1. Make the {decision}\n2. Write it\n\nthe {decision}\n\n3. Next\n"})
    assert adrs.dangling_citations(root) == []


def test_a_missing_anchor_is_named(tmp_path: Path) -> None:
    pointer = "Rationale: docs/design/architecture.md#"
    root = _cited_repo(tmp_path, {"src/a.py": f'"""M.\n\n{pointer}records\n{pointer}nope\n"""\n'})
    assert adrs.dangling_citations(root) == ["src/a.py:4: cites arch#" + "nope, which has no anchor"]


@pytest.mark.parametrize("name", ["0001-wrong-slug.md", "0001.md", "0001-A.md"])
def test_a_wrong_adr_slug_is_named_once(tmp_path: Path, name: str) -> None:
    """The number exists and the cited file does not: one failure, for the file name, not for the number."""
    wrong = "docs/adr/" + name
    root = _cited_repo(tmp_path, {"src/a.py": f'"""M.\n\nRationale: {wrong}\nRationale: {ADR_LINK}\n"""\n'})
    assert adrs.dangling_citations(root) == [f"src/a.py:3: cites {wrong}, which has no file"]


def test_a_relative_adr_link_is_read(tmp_path: Path) -> None:
    """The cited paths are built here, so this file holds no citation the repository check reads."""
    gone, wrong = "../adr/" + "9996-gone.md#one", "../adr/" + "0001-wrong.md#one"
    root = _cited_repo(tmp_path, {"docs/design/a.md": f"[{'9996'}#one]({gone})\n[{'0001'}#one]({wrong})\n"})
    assert adrs.dangling_citations(root) == [
        "docs/design/a.md:1: cites ADR " + "9996, which has no file",
        "docs/design/a.md:2: cites docs/adr/" + "0001-wrong.md, which has no file",
    ]


def test_r11_accepts_an_arch_link() -> None:
    assert r11_problem("# noqa: R06 reason: x docs/design/" + "architecture.md#docker") is None


def test_r11_accepts_a_package_decisions_link() -> None:
    assert r11_problem("# noqa: R05 reason: x " + "DECISIONS.md#guard-ends-turn-as-timeout") is None


def test_r11_refuses_the_retired_arch_link() -> None:
    retired = "docs/design/arch-" + "v" + "4.md#as-built-" + "0042"
    assert r11_problem(f"# noqa: R06 reason: x {retired}") == "missing docs/adr/NNNN"


def test_a_misspelled_slug_is_named(tmp_path: Path) -> None:
    """The slugs are built here, so this file holds no citation the repository check reads."""
    adr, arch = "ADR " + "0001#", "arch" + "#"
    root = _cited_repo(tmp_path, {"docs/a.md": f"{adr}One and {adr}one_two\n{arch}Records\n"})
    assert adrs.dangling_citations(root) == [
        f"docs/a.md:1: cites {adr}One, which has no anchor",
        f"docs/a.md:1: cites {adr}one_two, which has no anchor",
        f"docs/a.md:2: cites {arch}Records, which has no anchor",
    ]


def test_an_anchor_inside_a_fence_is_not_a_target(tmp_path: Path) -> None:
    root = _cited_repo(tmp_path, {"docs/a.md": "see arch" + "#example\n"})
    arch_md = root / "docs" / "design" / "architecture.md"
    arch_md.write_text('<a id="records"></a>\n\n```markdown\n<a id="example"></a>\n```\n', encoding="utf-8")
    assert adrs.dangling_citations(root) == ["docs/a.md:1: cites arch#" + "example, which has no anchor"]


def test_a_link_whose_text_names_another_anchor_is_named(tmp_path: Path) -> None:
    """The links are built here, so this file holds no citation the repository check reads."""
    path, arch = "../adr/" + "0001-a.md#", "arch" + "#"
    root = _cited_repo(
        tmp_path,
        {
            "docs/ok.md": f"[{'0001'}#one]({path}one) and [{arch}records](../design/architecture.md#records)\n",
            "docs/bad.md": f"[{'0001'}#two]({path}one)\n[{arch}gone](../design/architecture.md#records)\n",
        },
    )
    assert adrs.dangling_citations(root) == [
        f"docs/bad.md:1: the link text names {'0001'}#two and the link goes to {'0001'}#one",
        f"docs/bad.md:2: cites {arch}gone, which has no anchor",
        f"docs/bad.md:2: the link text names {arch}gone and the link goes to {arch}records",
    ]


def test_a_bare_citation_in_markdown_is_named(tmp_path: Path) -> None:
    """The citations are built here, so this file holds no citation the repository check reads."""
    one = "0001" + "#one"
    root = _cited_repo(
        tmp_path,
        {
            "docs/bad.md": f"a rule\n({one})\n",
            "docs/ok.md": f"[{one}](../adr/{'0001'}-a.md#one)\nx ADR\n{one}\n",
            "docs/adr/README.md": f"[{one}]({'0001'}-a.md#one)\n",
            "src/a.py": f"# ({one})\n",
        },
    )
    assert adrs.dangling_citations(root) == [f"docs/bad.md:2: cites {one} without ADR; cite ADR {one}"]


def test_a_bare_fragment_in_an_adr_is_named(tmp_path: Path) -> None:
    """The ADR path is built here, so this file holds no citation the repository check reads."""
    adr = "docs/adr/" + "0002-b.md"
    root = _cited_repo(tmp_path, {adr: "# 0002. B\n\n[one](#one)\na rule (#one)\n", "docs/a.md": "a heading (#one)\n"})
    assert adrs.dangling_citations(root) == [f"{adr}:4: a bare (#one); cite ADR NNNN#one"]


def test_a_quoted_slug_in_an_adr_is_named(tmp_path: Path) -> None:
    """A renamed decision leaves no trace in a line that names only its slug."""
    adr = "docs/adr/" + "0002-b.md"
    root = _cited_repo(tmp_path, {adr: "# 0002. B\n\nthe rule `one`, not `other`\n", "docs/a.md": "the word `one`\n"})
    assert adrs.dangling_citations(root) == [f"{adr}:3: a bare `one`; cite ADR NNNN#one"]


def _broken_root_links(root: Path) -> list[str]:
    return [
        f"{page.name}: {target}"
        for page in sorted(root.glob("*.md"))
        for target in re.findall(r"\]\((?!https?:|mailto:|#)([^)#\s]+)", page.read_text(encoding="utf-8"))
        if not (root / target).exists()
    ]


def test_every_relative_link_of_a_root_page_has_its_file() -> None:
    """``make docs`` reads ``docs/`` only, so nothing else reads the links of ``SECURITY.md``."""
    assert _broken_root_links(REPO) == []


def test_a_broken_root_link_is_named(tmp_path: Path) -> None:
    (tmp_path / "A.md").write_text("[a](A.md#x) [b](gone.md#y) [c](https://x.y/z)\n", encoding="utf-8")
    assert _broken_root_links(tmp_path) == ["A.md: gone.md"]


def test_a_word_that_ends_in_arch_is_not_an_arch_citation(tmp_path: Path) -> None:
    root = _cited_repo(tmp_path, {"docs/a.md": "re" + "search" + "#gone\n"})
    assert adrs.dangling_citations(root) == []
