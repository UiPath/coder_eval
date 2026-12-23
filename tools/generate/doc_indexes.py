"""The generated index surfaces: the doc indexes from the ``mkdocs.yml`` nav, and the ADR index.

Five regions are generated: the README's Documentation table, the "Where to go next" table in
``docs/index.md``, the ``## Docs`` and ``## Tutorials`` sections of ``docs/llms.txt``, and the
index of ``docs/adr/README.md``. Each region sits between a marker pair. ``write()`` fills the
regions, and ``make generate`` calls it. ``check()`` renders again and returns a diff per file
that drifted. It is the only checker.

The render depends on four invariants, which ``tests/test_generated_surfaces.py`` asserts: every
nav page has a blurb (tutorial leaves are exempt), every blurb has a nav page, every published
``docs/*.md`` is in the nav, and the hand-written table in ``docs/tutorials/README.md`` links the
nav's tutorial leaves in nav order.
"""

import difflib
import re
import sys
from pathlib import Path
from typing import Any, NamedTuple

import yaml

from tools.generate import adrs
from tools.generate.markers import replace_between


_START = "<!-- docs-index:start -->"
_END = "<!-- docs-index:end -->"
_START_DOCS = "<!-- docs-index:start:docs -->"
_END_DOCS = "<!-- docs-index:end:docs -->"
_START_TUT = "<!-- docs-index:start:tutorials -->"
_END_TUT = "<!-- docs-index:end:tutorials -->"

_SITE = "https://coder-eval.com"
_OUTSIDE_THE_NAV = ("adr/", "design/")
_TUTORIALS_GROUP = "Tutorials"
_TUTORIAL_README = "tutorials/README.md"


class NavPage(NamedTuple):
    """One nav leaf, in nav order.

    ``group`` is the parent group label (``"Advanced"``), or ``None`` for a top-level page.
    ``doc`` is the path relative to ``docs/`` (``agents/CODEX.md``).
    """

    group: str | None
    label: str
    doc: str


def _is_tutorial_leaf(doc: str) -> bool:
    return doc.startswith("tutorials/0")


def load_mkdocs(mkdocs_path: Path) -> dict[str, Any]:
    """Parse ``mkdocs.yml`` with a private ``SafeLoader`` subclass.

    ``mkdocs.yml`` carries ``!ENV [CI, false]``, which ``yaml.safe_load`` rejects. The subclass
    maps each local ``!`` tag to ``None`` and leaves the shared ``SafeLoader`` unchanged. The toc
    slugger's ``!!python/object/apply:<callable>`` becomes the plain dict
    ``{"apply": "<callable>", **mapping}``; every other ``!!python/...`` tag is still refused, so
    the loader never builds an object.
    """

    class _NavLoader(yaml.SafeLoader):
        pass

    _NavLoader.add_multi_constructor("!", lambda _loader, _suffix, _node: None)
    _NavLoader.add_multi_constructor(
        "tag:yaml.org,2002:python/object/apply:",
        lambda loader, suffix, node: {"apply": suffix, **loader.construct_mapping(node, deep=True)},
    )
    return yaml.load(mkdocs_path.read_text(encoding="utf-8"), Loader=_NavLoader)  # noqa: S506


def load_nav(mkdocs_path: Path) -> list[NavPage]:
    """The ``nav:`` leaves, in nav order."""
    pages: list[NavPage] = []
    for entry in load_mkdocs(mkdocs_path)["nav"]:
        ((label, value),) = entry.items()
        if isinstance(value, str):
            pages.append(NavPage(group=None, label=label, doc=value))
            continue
        for sub in value:
            ((sub_label, sub_doc),) = sub.items()
            pages.append(NavPage(group=label, label=sub_label, doc=sub_doc))
    return pages


def load_blurbs(mkdocs_path: Path) -> dict[str, str]:
    """The ``extra.docs_index`` map: a path relative to ``docs/`` to its one-line blurb."""
    return dict(load_mkdocs(mkdocs_path).get("extra", {}).get("docs_index", {}))


def route_for(doc: str) -> str:
    """The published route of a page.

    ``index.md`` and any ``README.md`` map to their directory. Other segments are lowered, and
    ``_`` and spaces become ``-``: ``agents/CLAUDE_CODE.md`` is ``/docs/agents/claude-code``.
    """
    parts = doc.removesuffix(".md").split("/")
    if parts[-1] in ("index", "README"):
        parts = parts[:-1]
    suffix = "/".join(seg.replace("_", "-").replace(" ", "-").lower() for seg in parts)
    return "/docs" + (f"/{suffix}" if suffix else "")


def _table_rows(nav: list[NavPage]) -> list[tuple[str, str]]:
    """(label, doc) in nav order, without ``index.md``, with the Tutorials group as one row."""
    rows: list[tuple[str, str]] = []
    for page in nav:
        if page.doc == "index.md":
            continue
        if page.group != _TUTORIALS_GROUP:
            rows.append((page.label, page.doc))
        elif (_TUTORIALS_GROUP, _TUTORIAL_README) not in rows:
            rows.append((_TUTORIALS_GROUP, _TUTORIAL_README))
    return rows


def _table(nav: list[NavPage], blurbs: dict[str, str], prefix: str) -> str:
    lines = ["| Guide | What's in it |", "| --- | --- |"]
    lines += [f"| [{label}]({prefix}{doc}) | {blurbs[doc]} |" for label, doc in _table_rows(nav)]
    return "\n".join(lines)


def render_readme_table(nav: list[NavPage], blurbs: dict[str, str]) -> str:
    """The README table. The links are relative to the repository root (``docs/...``)."""
    return _table(nav, blurbs, "docs/")


def render_index_table(nav: list[NavPage], blurbs: dict[str, str]) -> str:
    """The ``docs/index.md`` table. The links are relative to ``docs/``."""
    return _table(nav, blurbs, "")


def render_llms_docs(nav: list[NavPage], blurbs: dict[str, str]) -> str:
    """The ``## Docs`` list of ``llms.txt``: every page outside Tutorials, with absolute links."""
    return "\n".join(
        f"- [{page.label}]({_SITE}{route_for(page.doc)}): {blurbs[page.doc]}"
        for page in nav
        if page.group != _TUTORIALS_GROUP
    )


def render_llms_tutorials(nav: list[NavPage]) -> str:
    """The ``## Tutorials`` list of ``llms.txt``: the numbered tutorials, with absolute links."""
    return "\n".join(
        f"- [{page.label}]({_SITE}{route_for(page.doc)})"
        for page in nav
        if page.group == _TUTORIALS_GROUP and _is_tutorial_leaf(page.doc)
    )


def _blurb_required_docs(nav: list[NavPage]) -> list[str]:
    return [page.doc for page in nav if not _is_tutorial_leaf(page.doc)]


def missing_blurbs(nav: list[NavPage], blurbs: dict[str, str]) -> list[str]:
    """Nav pages, tutorial leaves excepted, that have no ``extra.docs_index`` blurb."""
    return [doc for doc in _blurb_required_docs(nav) if doc not in blurbs]


def orphan_blurbs(nav: list[NavPage], blurbs: dict[str, str]) -> list[str]:
    """Blurbs whose page is not in the nav."""
    required = set(_blurb_required_docs(nav))
    return sorted(doc for doc in blurbs if doc not in required)


def docs_missing_from_nav(repo_root: Path, nav: list[NavPage]) -> list[str]:
    """Pages under ``docs/`` that are not in the nav. ``docs/adr/`` and ``docs/design/`` are exempt."""
    docs_dir = repo_root / "docs"
    nav_docs = {page.doc for page in nav}
    published = (md.relative_to(docs_dir).as_posix() for md in sorted(docs_dir.rglob("*.md")))
    return [rel for rel in published if rel not in nav_docs and not rel.startswith(_OUTSIDE_THE_NAV)]


def tutorials_table_drift(repo_root: Path, nav: list[NavPage]) -> str | None:
    """A message when ``docs/tutorials/README.md`` does not link the nav's tutorial leaves, in order.

    The table is checked, not generated: its "You'll learn" column has no source in the nav.
    """
    table = (repo_root / "docs" / _TUTORIAL_README).read_text(encoding="utf-8")
    linked = re.findall(r"\]\((\d\d-[\w-]+\.md)\)", table)
    leaves = [page.doc.split("/")[-1] for page in nav if _is_tutorial_leaf(page.doc)]
    if linked != leaves:
        return f"docs/tutorials/README.md links {linked} but the nav has the tutorial leaves {leaves}"
    return None


def _rendered_files(repo_root: Path) -> dict[Path, str]:
    """The whole intended text of each generated file."""
    mkdocs = repo_root / "mkdocs.yml"
    nav, blurbs = load_nav(mkdocs), load_blurbs(mkdocs)
    readme, index, llms = repo_root / "README.md", repo_root / "docs/index.md", repo_root / "docs/llms.txt"
    adr_readme = repo_root / "docs/adr/README.md"
    llms_text = replace_between(llms.read_text(encoding="utf-8"), _START_DOCS, _END_DOCS, render_llms_docs(nav, blurbs))
    return {
        readme: replace_between(readme.read_text(encoding="utf-8"), _START, _END, render_readme_table(nav, blurbs)),
        index: replace_between(
            index.read_text(encoding="utf-8"), _START_DOCS, _END_DOCS, render_index_table(nav, blurbs)
        ),
        llms: replace_between(llms_text, _START_TUT, _END_TUT, render_llms_tutorials(nav)),
        adr_readme: adrs.render_readme(adr_readme.read_text(encoding="utf-8"), adr_readme.parent),
    }


def write(repo_root: Path) -> list[Path]:
    """Fill every surface in place. Returns every target; an unchanged file is not rewritten."""
    rendered = _rendered_files(repo_root)
    for path, text in rendered.items():
        if path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8")
    return list(rendered)


def check(repo_root: Path) -> dict[str, str]:
    """A unified diff per file whose text differs from the render. Empty means clean."""
    findings: dict[str, str] = {}
    for path, text in _rendered_files(repo_root).items():
        current = path.read_text(encoding="utf-8")
        if current != text:
            diff = difflib.unified_diff(
                current.splitlines(), text.splitlines(), f"{path} (on disk)", f"{path} (generated)", lineterm=""
            )
            findings[str(path)] = "\n".join(diff)
    return findings


if __name__ == "__main__":
    for written in write(Path(__file__).resolve().parents[2]):
        sys.stdout.write(f"wrote {written}\n")
