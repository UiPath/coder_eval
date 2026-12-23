"""The ``R12``, ``R13``, ``R14`` and ``R15`` rules, each judged on its own sources.

The ladder, with every rule id, has one home: ``tests/lint/README.md``. This module does not restate it. The tree
test of a per-file rule is ``test_no_violations`` in ``tests/test_lint_rules.py``.
"""

from pathlib import Path

import pytest

from tests.lint.rules.base import in_a_test_tree
from tests.lint.rules.r12_no_duplicate_body import duplicate_bodies
from tests.lint.rules.r13_no_dynamic_getattr_default import NoDynamicGetattrDefault
from tests.lint.rules.r14_one_literal_spelling import literal_spellings
from tests.lint.rules.r15_no_permissive_default import NoPermissiveDefault
from tests.lint.runner import PACKAGES, check_source


pytestmark = pytest.mark.lint

CORE = "src/coder_eval/example.py"


_BODY = "    a = x + 1\n    b = a * 2\n    return a + b\n"


def _module(root: Path, relative: str, source: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return path


def test_r12_names_each_copy_of_a_body_and_the_other_copy(tmp_path: Path) -> None:
    first = _module(tmp_path, "pkg/a.py", f"def one(x):\n{_BODY}")
    second = _module(tmp_path, "pkg/b.py", f"import os\n\n\ndef two(x):\n{_BODY}")
    violations = duplicate_bodies([tmp_path])
    assert [(v.rule_id, v.file, v.line) for v in violations] == [
        ("R12", first.as_posix(), 1),
        ("R12", second.as_posix(), 4),
    ]
    assert f"{second.as_posix()}:4 two" in violations[0].message
    assert f"{first.as_posix()}:1 one" in violations[1].message


def test_r12_ignores_a_docstring_difference(tmp_path: Path) -> None:
    _module(tmp_path, "a.py", f'def one(x):\n    """One."""\n{_BODY}')
    _module(tmp_path, "b.py", f'def two(x):\n    """Two."""\n{_BODY}')
    assert len(duplicate_bodies([tmp_path])) == 2


def test_r12_counts_nested_statements(tmp_path: Path) -> None:
    body = "    if x:\n        return 1\n    return 2\n"
    _module(tmp_path, "a.py", f"def one(x):\n{body}")
    _module(tmp_path, "b.py", f"async def two(x):\n{body}")
    assert len(duplicate_bodies([tmp_path])) == 2


def test_r12_leaves_a_two_statement_body_alone(tmp_path: Path) -> None:
    body = "    a = x + 1\n    return a\n"
    _module(tmp_path, "a.py", f"def one(x):\n{body}")
    _module(tmp_path, "b.py", f"def two(x):\n{body}")
    assert duplicate_bodies([tmp_path]) == []


def test_r12_leaves_bodies_that_differ_in_one_name_alone(tmp_path: Path) -> None:
    _module(tmp_path, "a.py", f"def one(x):\n{_BODY}")
    _module(tmp_path, "b.py", f"def two(x):\n{_BODY.replace('b', 'c')}")
    assert duplicate_bodies([tmp_path]) == []


def test_r12_is_suppressed_on_one_def_line_only(tmp_path: Path) -> None:
    _module(tmp_path, "a.py", f"def one(x):  # noqa: R12 reason: x docs/adr/0020\n{_BODY}")
    second = _module(tmp_path, "b.py", f"def two(x):\n{_BODY}")
    assert [v.file for v in duplicate_bodies([tmp_path])] == [second.as_posix()]


def test_r12_a_noqa_spelled_inside_a_string_does_not_suppress(tmp_path: Path) -> None:
    _module(tmp_path, "a.py", 'def one(x, doc="# noqa: R12 reason: x docs/adr/' + '0020"):\n' + _BODY)
    _module(tmp_path, "b.py", "def two(x):\n" + _BODY)
    assert len(duplicate_bodies([tmp_path])) == 2


def test_r12_is_not_suppressed_by_a_noqa_without_a_reason(tmp_path: Path) -> None:
    _module(tmp_path, "a.py", f"def one(x):  # noqa: R12\n{_BODY}")
    _module(tmp_path, "b.py", f"def two(x):\n{_BODY}")
    assert len(duplicate_bodies([tmp_path])) == 2


def test_r12_skips_a_test_tree(tmp_path: Path) -> None:
    _module(tmp_path, "pkg/a.py", f"def one(x):\n{_BODY}")
    _module(tmp_path, "tests/test_a.py", f"def two(x):\n{_BODY}")
    assert duplicate_bodies([tmp_path]) == []


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("tests/test_x.py", True),
        ("harnesses/p/tests/test_x.py", True),
        ("harnesses\\p\\tests\\test_x.py", True),
        ("src/coder_eval/testing/kit.py", False),
        ("src/coder_eval/pipeline/tests_view.py", False),
    ],
)
def test_a_test_tree_is_a_tests_path_segment(path: str, expected: bool) -> None:
    assert in_a_test_tree(path) is expected


def test_r12_no_function_body_is_copied_in_the_shipped_packages() -> None:
    violations = duplicate_bodies(PACKAGES)
    assert violations == [], "\n".join(str(violation) for violation in violations)


def _r13(source: str) -> list[str]:
    return [violation.message for violation in check_source(source, CORE, rules=[NoDynamicGetattrDefault])]


def test_r13_names_a_computed_name_with_a_default() -> None:
    assert _r13("getattr(x, name, None)\n") == [
        "getattr with a computed name and a default hides a renamed field as the default; "
        "read the attribute, or pass a typed accessor"
    ]


@pytest.mark.parametrize(
    "source",
    ["getattr(x, 'a', None)\n", "getattr(x, name)\n", "obj.getattr(x, name, None)\n", "getattr(x, *args)\n"],
    ids=["literal-name", "two-arguments", "a-method", "starred"],
)
def test_r13_leaves_other_getattr_calls_alone(source: str) -> None:
    assert _r13(source) == []


def test_r13_is_suppressed_by_a_noqa_with_a_reason_and_an_adr() -> None:
    assert _r13("getattr(x, name, None)  # noqa: R13 reason: x docs/adr/0020\n") == []


def test_r13_is_not_suppressed_by_a_bare_noqa() -> None:
    assert len(_r13("getattr(x, name, None)  # noqa: R13\n")) == 1


def test_r14_names_each_spelling_of_one_member_set(tmp_path: Path) -> None:
    first = _module(tmp_path, "pkg/a.py", 'from typing import Literal\n\nX = Literal["a", "b"]\n')
    second = _module(tmp_path, "pkg/b.py", 'import typing\n\n\ndef f(x: typing.Literal["b", "a"]) -> None: ...\n')
    violations = literal_spellings([tmp_path])
    assert [(v.rule_id, v.file, v.line) for v in violations] == [
        ("R14", first.as_posix(), 3),
        ("R14", second.as_posix(), 4),
    ]
    assert violations[0].message == (
        f"Literal['a', 'b'] is also spelled at {second.as_posix()}:4; define one alias and import it"
    )
    assert f"{first.as_posix()}:3" in violations[1].message


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ('Literal["a"]', 'Literal["a"]'),
        ('Literal["a", "b"]', 'Literal["a", "b", "c"]'),
        ('Literal["a", 1]', 'Literal["a", 2]'),
    ],
    ids=["one-member", "another-set", "one-string-member"],
)
def test_r14_leaves_other_sets_alone(tmp_path: Path, first: str, second: str) -> None:
    _module(tmp_path, "a.py", f"X = {first}\n")
    _module(tmp_path, "b.py", f"Y = {second}\n")
    assert literal_spellings([tmp_path]) == []


def test_r14_leaves_one_spelling_alone(tmp_path: Path) -> None:
    _module(tmp_path, "a.py", 'X = Literal["a", "b"]\n')
    _module(tmp_path, "b.py", "from a import X\n\n\ndef f(x: X) -> X:\n    return x\n")
    assert literal_spellings([tmp_path]) == []


def test_r14_is_suppressed_on_one_line_only(tmp_path: Path) -> None:
    _module(tmp_path, "a.py", 'X = Literal["a", "b"]  # noqa: R14 reason: x docs/adr/0020\n')
    second = _module(tmp_path, "b.py", 'Y = Literal["a", "b"]\n')
    assert [v.file for v in literal_spellings([tmp_path])] == [second.as_posix()]


def test_r14_is_not_suppressed_by_a_bare_noqa(tmp_path: Path) -> None:
    _module(tmp_path, "a.py", 'X = Literal["a", "b"]  # noqa: R14\n')
    _module(tmp_path, "b.py", 'Y = Literal["a", "b"]\n')
    assert len(literal_spellings([tmp_path])) == 2


def test_r14_skips_a_test_tree(tmp_path: Path) -> None:
    _module(tmp_path, "pkg/a.py", 'X = Literal["a", "b"]\n')
    _module(tmp_path, "tests/test_a.py", 'Y = Literal["a", "b"]\n')
    assert literal_spellings([tmp_path]) == []


def test_r14_each_literal_member_set_is_spelled_once_in_the_shipped_packages() -> None:
    violations = literal_spellings(PACKAGES)
    assert violations == [], "\n".join(str(violation) for violation in violations)


def _r15(source: str, path: str = CORE) -> list[str]:
    return [violation.message for violation in check_source(source, path, rules=[NoPermissiveDefault])]


@pytest.mark.parametrize(
    "source",
    [
        "p.chmod(mode | 0o044)\n",
        "p.chmod(mode | stat.S_IROTH)\n",
        "os.chmod(p, mode | S_IRWXG)\n",
        "os.fchmod(fd, mode | 0o004)\n",
    ],
    ids=["octal-bits", "stat-attribute", "stat-name", "fchmod"],
)
def test_r15_names_a_permissive_default(source: str) -> None:
    assert len(_r15(source)) == 1


@pytest.mark.parametrize(
    "source",
    [
        "p.chmod(0o755)\n",
        "p.chmod(stat.S_IMODE(m) | stat.S_IRWXU)\n",
        "p.touch(mode | 0o044)\n",
    ],
    ids=["no-or", "owner-bits", "not-a-chmod"],
)
def test_r15_leaves_other_code_alone(source: str) -> None:
    assert _r15(source) == []


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("harnesses/coder_eval_x/coder_eval_x/harness.py", 1),
        ("vendors/uipath/coder_eval_uipath/a.py", 1),
        ("harnesses/coder_eval_x/tests/test_y.py", 0),
        ("src/coder_eval/tests/a.py", 0),
        ("tools/a.py", 0),
    ],
    ids=["a-harness", "a-vendor", "a-harness-test", "a-package-test", "outside-the-packages"],
)
def test_r15_is_scoped_to_the_shipped_code_outside_the_tests(path: str, expected: int) -> None:
    assert len(_r15("p.chmod(mode | 0o044)\n", path)) == expected


def test_r15_is_suppressed_by_a_noqa_with_a_reason_and_an_adr() -> None:
    assert _r15("p.chmod(mode | 0o044)  # noqa: R15 reason: x docs/adr/0020\n") == []


def test_r15_is_not_suppressed_by_a_bare_noqa() -> None:
    assert len(_r15("p.chmod(mode | 0o044)  # noqa: R15\n")) == 1
