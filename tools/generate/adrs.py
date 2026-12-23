"""What the tree knows about ADR files: the file-name pattern, the template, the README index, and one check.

A decision is a bullet ``- <a id="slug"></a>**Name.**``; it is cited as ``ADR NNNN#slug``, and an
architecture section as ``arch#<slug>``, never by number.

``render_readme`` fills the index region of ``docs/adr/README.md`` from each file's H1 and refuses
a file that ``template_problem`` or ``size_problem`` names;
``tools.generate.doc_indexes`` writes and checks it as one of the R09 surfaces. The index is the last
thing in the README, so a row appended after it is refused, not lost. ``dangling_citations`` is
asserted by ``tests/test_citations.py``.
"""

import bisect
import itertools
import re
import shutil
import subprocess
from collections.abc import Iterable, Iterator
from pathlib import Path

from tools.generate.markers import replace_between


ADR_FILE = re.compile(r"^\d{4}-[a-z0-9-]+\.md$")
START = "<!-- adr-index:start -->"
END = "<!-- adr-index:end -->"
_H1 = re.compile(r"# (\d{4})\. (.+)")
_CITATION = re.compile(r"\bADRs?\s+\d{4}(?:(?:,?\s+and\s+|,\s*|\u2013|-)\d{4})*|\badr/\d{4}")
_SLUG = r"[a-z0-9]+(?:-[a-z0-9]+)*"
_CITED = r"\w+(?:-\w+)*"
_ARCH = r"\barch(?:itecture\.md)?"
_ARCH_CITATION = re.compile(rf"{_ARCH}#({_CITED})(?![\w-])")
_ADR_PATH = re.compile(r"\badr/(\d{4}[\w.-]*\.md)")
ARCH = "docs/design/architecture.md"
_ANCHOR = re.compile(rf'<a id="({_SLUG})"></a>')
GIT = shutil.which("git") or "git"
CITATION_EXCLUDED = ("CHANGELOG.md", "fixtures/", "c/")
"""The tracked paths ``dangling_citations`` does not read: the release history and the captured oracle data."""


SECTIONS = ("Context", "Decision", "Alternatives rejected", "Consequences")
"""The sections of an ADR, in order; no other ``##`` heading is allowed outside a code fence."""
DECISION_WORDS = 120
"""The most words in one decision bullet."""
ADR_WORDS = 1500
"""The most words in one ADR."""
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
_ITEM = re.compile(r"^(?:\d+\.|-) ")
_DECISION_ITEM = re.compile(rf'^- <a id="({_SLUG})"></a>\*\*')
_HEADING = re.compile(r"#{1,6} ")
_TAG = re.compile(r"</?[A-Za-z][^<>\n]*>")
_ANCHOR_CITATION = re.compile(rf"\bADR\s+(\d{{4}})#({_CITED})(?![\w-])|\badr/(\d{{4}})[\w.-]*\.md#({_CITED})(?![\w-])")
_LINK = re.compile(
    rf"\[(?:ADR )?(\d{{4}}#{_CITED})\]\([^)\s]*?adr/(\d{{4}})[\w.-]*\.md#({_CITED})\)"
    + rf"|\[(arch#{_CITED})\]\([^)\s]*?architecture\.md#({_CITED})\)"
)
_BARE_CITATION = re.compile(rf"(?<![\w/#\[-])(\d{{4}}#{_CITED})(?![\w-])")
_BARE_FRAGMENT = re.compile(rf"(?<!\])\((#{_CITED})\)")
_QUOTED_SLUG = re.compile(rf"`({_SLUG})`")
_NUMBERED = re.compile(
    r"\b(?i:decisions?)(?:[ \t]+|[ \t]*\n[ \t]*(?=\d+\b(?![.)][ \t])))\d+\b"
    + rf"|(?:{_ARCH}`?|\barchitecture|\bcontract)\s*\u00a7"
    + rf"|{_ARCH}#{_SLUG}(?:\]\([^)\s]*\)|\))?(?:,?\s+(?:items?|rules?)\s+\d|\.\d)"
)


def _unfenced(text: str) -> Iterator[str]:
    fence = ""
    for line in text.splitlines():
        if match := _FENCE.match(line):
            fence = "" if fence and match.group(1).startswith(fence) else fence or match.group(1)
            continue
        if not fence:
            yield line


def _decision_lines(text: str) -> list[str]:
    lines = list(_unfenced(text))
    start = lines.index("## Decision") + 1 if "## Decision" in lines else len(lines)
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("## ")), len(lines))
    return lines[start:end]


def _decision_items(text: str) -> list[str]:
    return [line for line in _decision_lines(text) if _ITEM.match(line)]


def decision_anchors(text: str) -> list[str]:
    """The anchor of each decision of one ADR, in order; an item with no anchor is left out."""
    return [m.group(1) for line in _decision_items(text) if (m := _DECISION_ITEM.match(line))]


def template_problem(text: str) -> str | None:
    """Why one ADR's text is not in the template, or ``None`` when it is."""
    lines = list(_unfenced(text))
    headings = [line[3:].strip() for line in lines if line.startswith("## ")]
    if tuple(headings) != SECTIONS:
        return f"the sections are {headings}, not {list(SECTIONS)}"
    if any(line.startswith("### ") for line in lines):
        return "a `###` heading: the decisions are one flat list"
    if any(_HEADING.match(line) and not line.startswith("## ") for line in lines[1:]):
        return "a heading outside the four sections"
    if any(re.match(r"- \*\*[\w ]+:\*\*", line) for line in lines[: lines.index("## Context")]):
        return "a `- **Key:**` header line: an ADR has no Status and no Date"
    items = _decision_items(text)
    if not items:
        return "no decision"
    if numbered := next((line for line in items if not line.startswith("- ")), None):
        return f'a numbered decision: a decision is - <a id="slug"></a>**Name.** ({numbered[:40]})'
    if bare := next((line for line in items if not _DECISION_ITEM.match(line)), None):
        return f"a decision without an anchor and a bold name: {bare[:40]}"
    anchors = decision_anchors(text)
    repeated = sorted({a for a in anchors if anchors.count(a) > 1})
    return f"the anchor {repeated[0]} appears twice" if repeated else None


def _words(lines: Iterable[str]) -> int:
    return sum(len(_TAG.sub(" ", line).split()) for line in lines)


def _decision_words(text: str) -> dict[str, int]:
    words: dict[str, int] = {}
    anchor = ""
    for line in _decision_lines(text):
        if match := _DECISION_ITEM.match(line):
            anchor = match.group(1)
        if anchor:
            words[anchor] = words.get(anchor, 0) + _words([line])
    return words


def size_problem(text: str) -> str | None:
    """Which decisions are over ``DECISION_WORDS`` and whether the ADR is over ``ADR_WORDS``, or ``None``.

    The text is one that ``template_problem`` passes. An HTML tag and a line of a code fence are not words.
    """
    problems: list[str] = []
    if over := [f"{a} ({n:,} words)" for a, n in _decision_words(text).items() if n > DECISION_WORDS]:
        subject, verb = ("decision", "is") if len(over) == 1 else ("decisions", "are")
        problems.append(f"the {subject} {' and '.join(over)} {verb} over {DECISION_WORDS} words")
    if (total := _words(_unfenced(text))) > ADR_WORDS:
        problems.append(f"{total:,} words, over {ADR_WORDS:,}")
    return "; ".join(problems) or None


def adr_files(adr_dir: Path) -> list[Path]:
    """Every ``NNNN-<slug>.md`` in ``adr_dir``, sorted by name.

    Raises ``ValueError`` naming both files when two share a number.
    """
    paths = sorted(path for path in adr_dir.glob("*.md") if ADR_FILE.fullmatch(path.name))
    for first, second in itertools.pairwise(paths):
        if first.name[:4] == second.name[:4]:
            raise ValueError(f"{first.name} and {second.name} share the number {first.name[:4]}")
    return paths


def _index_row(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    h1 = _H1.match(text.split("\n", 1)[0])
    if h1 is None:
        raise ValueError(f"{path.name}: the first line is not `# NNNN. Title`")
    if h1.group(1) != path.name[:4]:
        raise ValueError(f"{path.name}: the H1 number {h1.group(1)} is not the file's number")
    if not h1.group(2).strip():
        raise ValueError(f"{path.name}: the H1 title is empty")
    if "|" in h1.group(2):
        raise ValueError(f"{path.name}: a `|` in the H1 breaks the index row")
    if problem := template_problem(text) or size_problem(text):
        raise ValueError(f"{path.name}: {problem}")
    return f"| [{path.name[:4]}]({path.name}) | {h1.group(2).strip()} |"


def render_index(adr_dir: Path) -> str:
    """The index table: a header row, a separator row, and one row per ADR file in name order.

    Raises ``ValueError`` naming the file whose H1 is missing or numbered wrong, whose H1 holds a
    ``|``, whose text is not in the template (``template_problem``), or whose text is over a size
    limit (``size_problem``).
    """
    return "\n".join(["| ADR | Title |", "|---|---|", *map(_index_row, adr_files(adr_dir))])


def render_readme(readme_text: str, adr_dir: Path) -> str:
    """``readme_text`` with its index region rendered from ``adr_dir``.

    Raises ``ValueError`` when anything but whitespace follows the end marker.
    """
    if readme_text.partition(END)[2].strip():
        raise ValueError("docs/adr/README.md: text after the index; a backlog row goes in docs/design/backlog.md")
    return replace_between(readme_text, START, END, render_index(adr_dir))


def arch_anchors(repo_root: Path) -> frozenset[str]:
    """Every ``<a id="...">`` anchor of ``docs/design/architecture.md``; empty when the file is absent."""
    path = repo_root / ARCH
    if not path.is_file():
        return frozenset()
    return frozenset(_ANCHOR.findall("\n".join(_unfenced(path.read_text(encoding="utf-8")))))


def _tracked_texts(repo_root: Path) -> Iterator[tuple[str, str]]:
    listed = subprocess.run(
        [GIT, "-C", repo_root.as_posix(), "ls-files", "-z"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=True,
    )
    for rel in filter(None, listed.stdout.split("\0")):
        if rel.startswith(CITATION_EXCLUDED) or rel.endswith(".jsonl"):
            continue
        try:
            yield rel, (repo_root / rel).read_text(encoding="utf-8")
        except (UnicodeDecodeError, IsADirectoryError, FileNotFoundError):
            continue


def _by_line(text: str, problems: Iterator[tuple[int, str]]) -> dict[int, list[str]]:
    """Each problem under the line where its citation starts; a citation can wrap over a line end."""
    starts = [0, *(i + 1 for i, char in enumerate(text) if char == "\n")]
    by_line: dict[int, list[str]] = {}
    for offset, problem in problems:
        by_line.setdefault(bisect.bisect_right(starts, offset), []).append(problem)
    return by_line


def citation_lines(text: str) -> list[int]:
    """Each line where an ADR or architecture citation starts; a citation can wrap over a line end."""
    return sorted(
        _by_line(
            text, ((match.start(), "") for pattern in (_CITATION, _ARCH_CITATION) for match in pattern.finditer(text))
        )
    )


def _number_problems(text: str, existing: set[str]) -> Iterator[tuple[int, str]]:
    for match in _CITATION.finditer(text):
        for number in sorted(set(re.findall(r"\d{4}", match.group(0))) - existing):
            yield match.start(), f"cites ADR {number}, which has no file"


def _anchor_problems(text: str, anchors: dict[str, frozenset[str]]) -> Iterator[tuple[int, str]]:
    for match in _ANCHOR_CITATION.finditer(text):
        number, slug = match.group(1) or match.group(3), match.group(2) or match.group(4)
        if number in anchors and slug not in anchors[number]:
            yield match.start(), f"cites ADR {number}#{slug}, which has no anchor"
    for match in _NUMBERED.finditer(text):
        yield match.start(), "cites by number; cite the anchor"
    for match in _LINK.finditer(text):
        named = match.group(1) or match.group(4)
        target = f"{match.group(2)}#{match.group(3)}" if match.group(1) else f"arch#{match.group(5)}"
        if named != target:
            yield match.start(), f"the link text names {named} and the link goes to {target}"


def _bare_problems(rel: str, text: str, slugs: frozenset[str]) -> Iterator[tuple[int, str]]:
    if not rel.endswith(".md"):
        return
    whole = [match.span() for pattern in (_ANCHOR_CITATION, _LINK) for match in pattern.finditer(text)]
    for match in _BARE_CITATION.finditer(text):
        if not any(start <= match.start() < end for start, end in whole):
            yield match.start(), f"cites {match.group(1)} without ADR; cite ADR {match.group(1)}"
    if rel.startswith("docs/adr/"):
        for match in _BARE_FRAGMENT.finditer(text):
            yield match.start(), f"a bare ({match.group(1)}); cite ADR NNNN{match.group(1)}"
        for match in _QUOTED_SLUG.finditer(text):
            if match.group(1) in slugs:
                yield match.start(), f"a bare `{match.group(1)}`; cite ADR NNNN#{match.group(1)}"


def dangling_citations(repo_root: Path) -> list[str]:
    """Each tracked line that cites a missing ADR number, file, decision or architecture.md anchor.

    An ADR citation is ``ADR NNNN``, ``ADRs NNNN and NNNN`` (a list) or a path ``adr/NNNN``, as in
    ``docs/adr/`` or ``../adr/``; an ``adr/NNNN...md`` path whose number exists must also name the
    file exactly. A decision is cited by its anchor, ``ADR NNNN#slug`` or a path or link ending
    ``adr/NNNN-x.md#slug``, and the slug must be a decision anchor of that ADR. An architecture
    citation is ``arch#<id>`` or any path or link ending ``architecture.md#<id>``. A decision,
    section or item number is refused, and so is a Markdown link whose text names one anchor and
    whose target is another. In a ``*.md`` file, ``NNNN#slug`` without ``ADR`` is refused, except
    directly after a ``[``, and so is, in a file under ``docs/adr/``, a
    ``(#slug)`` that is no link target or a decision's slug alone in backticks. A citation may
    wrap over a line end; it is named at the line where it starts. The paths in
    ``CITATION_EXCLUDED`` and ``*.jsonl`` files are not read, nor is a file that is not UTF-8.
    """
    paths_by_name = {path.name: path for path in adr_files(repo_root / "docs/adr")}
    names = set(paths_by_name)
    existing = {name[:4] for name in names}
    decisions = {
        name[:4]: frozenset(decision_anchors(path.read_text(encoding="utf-8"))) for name, path in paths_by_name.items()
    }
    slugs = frozenset().union(*decisions.values())
    anchors = arch_anchors(repo_root)
    found: list[str] = []
    for rel, text in _tracked_texts(repo_root):
        numbers = _by_line(text, _number_problems(text, existing))
        cited = _by_line(text, itertools.chain(_anchor_problems(text, decisions), _bare_problems(rel, text, slugs)))
        for lineno, line in enumerate(text.splitlines(), 1):
            found += [f"{rel}:{lineno}: {problem}" for problem in numbers.get(lineno, [])]
            paths = {match.group(1) for match in _ADR_PATH.finditer(line)}
            found += [
                f"{rel}:{lineno}: cites docs/adr/{name}, which has no file"
                for name in sorted(paths - names)
                if name[:4] in existing
            ]
            named = {match.group(1) for match in _ARCH_CITATION.finditer(line)}
            found += [f"{rel}:{lineno}: cites arch#{a}, which has no anchor" for a in sorted(named - anchors)]
            found += [f"{rel}:{lineno}: {problem}" for problem in cited.get(lineno, [])]
    return found
