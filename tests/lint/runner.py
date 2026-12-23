"""Runs every ``Rnn`` rule over the package and the plugins, honouring ``# noqa: Rnn`` suppressions.

Each file is parsed once and handed to every rule in :data:`ALL_RULES`. A violation is dropped
only when a comment token on a line the offending node spans holds a ``# noqa: Rnn`` that R11
accepts. A string that spells ``# noqa`` does not suppress. A suppression without a reason and an
ADR link does not suppress, and R11's own tree test then fails the build, so a bare ``noqa``
cannot hide a rule quietly.
"""

import ast
import contextlib
import io
import re
import tokenize
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from tests.lint.rules.base import BaseRule
from tests.lint.rules.r01_models_extra_and_frozen import ModelsExtraAndFrozen
from tests.lint.rules.r02_filenames_only_in_run_store import FilenamesOnlyInRunStore
from tests.lint.rules.r03_score_matched_exhaustively import ScoreMatchedExhaustively
from tests.lint.rules.r04_unmeasured_is_none import UnmeasuredIsNone
from tests.lint.rules.r05_timing_only_in_kernel_timing import TimingOnlyInKernelTiming
from tests.lint.rules.r06_explicit_stdin_and_env import ExplicitStdinAndEnv
from tests.lint.rules.r07_no_kind_name_outside_plugins import NoKindNameOutsidePlugins
from tests.lint.rules.r10_decoder_is_pure import DecoderIsPure
from tests.lint.rules.r13_no_dynamic_getattr_default import NoDynamicGetattrDefault
from tests.lint.rules.r15_no_permissive_default import NoPermissiveDefault
from tests.lint.rules.r16_adapter_imports import AdapterImports
from tests.lint.rules.r17_text_subprocess_names_encoding import TextSubprocessNamesEncoding
from tests.lint.rules.r18_dollar_anchor_needs_fullmatch import DollarAnchorNeedsFullmatch
from tests.lint.violation import Violation
from tools.workspace import EXTENSION_TREES, REPO, extension_packages


type RuleClass = type[BaseRule]

ALL_RULES: list[RuleClass] = [
    ModelsExtraAndFrozen,
    FilenamesOnlyInRunStore,
    ScoreMatchedExhaustively,
    UnmeasuredIsNone,
    TimingOnlyInKernelTiming,
    ExplicitStdinAndEnv,
    NoKindNameOutsidePlugins,
    DecoderIsPure,
    NoDynamicGetattrDefault,
    NoPermissiveDefault,
    AdapterImports,
    TextSubprocessNamesEncoding,
    DollarAnchorNeedsFullmatch,
]

_rule_ids = [rule.id for rule in ALL_RULES]
assert len(set(_rule_ids)) == len(_rule_ids), (
    f"duplicate rule id(s): {sorted({i for i in _rule_ids if _rule_ids.count(i) > 1})}"
)

PARSE_FAILURE_ID: Final = "R00"
"""The id of a module that does not parse or read. ``external`` lists it, so that a ``noqa`` can
name it; the ladder has no row for it."""

SRC = REPO / "src" / "coder_eval"


def shipped_packages(repo_root: Path) -> list[Path]:
    """Every package the gate judges as shipped code: ``src/coder_eval``, ``src/coder_eval_adapter`` and
    each package of a workspace tree, without its tests."""
    return [repo_root / "src" / "coder_eval", repo_root / "src" / "coder_eval_adapter", *extension_packages(repo_root)]


PACKAGES: list[Path] = shipped_packages(REPO)
"""Every package that `shipped_packages` names. The size budget judges these trees."""

PLUGIN_TESTS: list[Path] = [path for tree in EXTENSION_TREES for path in sorted(REPO.glob(f"{tree}/*/tests"))]
"""Each plugin's own test tree."""

ROOTS: list[Path] = [*PACKAGES, *PLUGIN_TESTS, REPO / "tools"]
"""Every tree the ladder judges: the package, each package of a workspace tree and its tests, and
the repository tools.

A plugin's or vendor's own tests are judged too: they are the file a third-party author copies.
`PACKAGES` stops at each package's own sources, because the module size budget is an economy of
shipped code."""

TEST_ROOTS: list[Path] = [REPO / "tests", *PLUGIN_TESTS]
"""The trees R19 judges. `ROOTS` holds no root ``tests/`` tree: the other rules judge shipped code, the
plugins' own tests and the repository tools."""

_NOQA = re.compile(r"#\s*noqa:\s*([A-Z]+\d+(?:\s*,\s*[A-Z]+\d+)*)")
_NOQA_R = re.compile(r"#\s*noqa:[^\n]*\bR\d\d\b")
_REASON = re.compile(r"\breason:")
_ADR = re.compile(r"docs/adr/\d{4}|architecture\.md#[a-z0-9-]+|DECISIONS\.md#[a-z0-9-]+")


def r11_problem(comment: str) -> str | None:
    """Why one comment breaks R11, or ``None`` when it does not."""
    if not _NOQA_R.search(comment):
        return None
    missing = [name for name, pattern in (("reason:", _REASON), ("docs/adr/NNNN", _ADR)) if not pattern.search(comment)]
    return f"missing {' and '.join(missing)}" if missing else None


def comment_lines(source: str) -> dict[int, str]:
    """Each comment token of ``source``, by its line. A string that spells ``# noqa`` is not a comment.

    A source that the tokenizer cannot finish keeps the comments read before the error.
    """
    comments: dict[int, str] = {}
    with contextlib.suppress(SyntaxError, tokenize.TokenError, ValueError):
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.COMMENT:
                comments[token.start[0]] = token.string
    return comments


def is_suppressed(comments: Mapping[int, str], violation: Violation) -> bool:
    """A ``# noqa: Rnn`` comment on a line the violation covers suppresses it, if R11 accepts the comment.

    ``comments`` is `comment_lines` of the module. The suppression is read from the comment token,
    so neither a string nor code on the line can spell one. The rule chooses how far that reach
    goes through ``Violation.end_line`` (see ``BaseRule.violation``). The ``Rnn`` code may sit
    anywhere in the code list.
    """
    if violation.line == 0:
        return False
    for line in range(violation.line, max(violation.line, violation.end_line or violation.line) + 1):
        comment = comments.get(line, "")
        match = _NOQA.search(comment)
        if match is None:
            continue
        if r11_problem(comment[match.start() :]) is not None:
            continue
        if violation.rule_id in {code.strip() for code in match.group(1).split(",")}:
            return True
    return False


def check_source(source: str, path: str, rules: list[RuleClass] | None = None) -> list[Violation]:
    """Run ``rules`` over one module's text. ``path`` is what the rules scope on."""
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as error:
        return [
            Violation(
                rule_id=PARSE_FAILURE_ID, file=path, line=error.lineno or 0, col=0, message=f"SyntaxError: {error.msg}"
            )
        ]

    comments = comment_lines(source)
    return [
        violation
        for rule_class in (rules if rules is not None else ALL_RULES)
        for violation in rule_class(path).check(tree)
        if not is_suppressed(comments, violation)
    ]


def rule_path(path: Path) -> str:
    """The path a rule scopes on: relative to the repository for a file in it, else absolute.

    The directories above the checkout never decide a scope.
    """
    return path.relative_to(REPO).as_posix() if path.is_relative_to(REPO) else path.as_posix()


def check_file(path: Path, rules: list[RuleClass] | None = None) -> list[Violation]:
    scoped = rule_path(path)
    try:
        source = path.read_text(encoding="utf-8")
    except OSError as error:
        return [Violation(rule_id=PARSE_FAILURE_ID, file=scoped, line=0, col=0, message=f"IOError: {error}")]
    return check_source(source, scoped, rules)


def check_paths(paths: list[Path], rules: list[RuleClass] | None = None) -> list[Violation]:
    violations: list[Violation] = []
    for path in paths:
        if path.is_dir():
            for module in sorted(path.rglob("*.py")):
                violations.extend(check_file(module, rules))
        elif path.suffix == ".py":
            violations.extend(check_file(path, rules))
    return sorted(violations, key=lambda violation: (violation.file, violation.line, violation.col))
