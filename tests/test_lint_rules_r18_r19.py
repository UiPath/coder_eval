"""The ``R18`` and ``R19`` rules, judged on their own sources, and the binding reader they share.

The ladder, with every rule id, has one home: ``tests/lint/README.md``. This module does not restate it. The tree
test of R18 is ``test_no_violations`` in ``tests/test_lint_rules.py``; R19 has its own roots, so its tree test
is here.
"""

import ast

import pytest

from tests.lint.rules.base import bindings
from tests.lint.rules.r18_dollar_anchor_needs_fullmatch import DollarAnchorNeedsFullmatch
from tests.lint.rules.r19_test_spawn_env_keeps_systemroot import FreshEnvKeepsSystemroot, deselected_marks
from tests.lint.runner import TEST_ROOTS, check_paths, check_source


pytestmark = pytest.mark.lint


def _r18(source: str, path: str = "src/coder_eval/cli/example.py") -> list[str]:
    return [violation.message for violation in check_source(source, path, rules=[DollarAnchorNeedsFullmatch])]


@pytest.mark.parametrize(
    "source",
    [
        'P = re.compile("a$")\nP.match(s)\n',
        'P = re.compile("a$")\nP.search(s)\n',
        'P: Final = re.compile("a$")\nP.match(s)\n',
        're.match("^a$", s)\n',
        're.search("a$", s)\n',
        'def f(s):\n    p = re.compile("a$")\n    return p.match(s)\n',
        'import re as regex\nP = regex.compile("a$")\nP.match(s)\n',
        r'P = re.compile("a\\\\$")' + "\nP.match(s)\n",
        'P = re.compile("a$", re.I)\nP.match(s)\n',
        'P = re.compile("a$", flags=re.I)\nP.match(s)\n',
        'P = re.compile("(?i)a$")\nP.match(s)\n',
        'M = 0\nP = re.compile("a$", M)\nP.match(s)\n',
    ],
    ids=[
        "a-compiled-name-with-match",
        "a-compiled-name-with-search",
        "an-annotated-binding",
        "a-literal-in-re-match",
        "a-literal-in-re-search",
        "a-binding-inside-a-function",
        "a-module-alias",
        "an-escaped-backslash-before-the-anchor",
        "a-positional-flag-that-is-not-multiline",
        "a-keyword-flag-that-is-not-multiline",
        "an-inline-flag-that-is-not-multiline",
        "a-local-name-m-is-no-flag",
    ],
)
def test_r18_names_an_anchored_pattern_applied_with_match_or_search(source: str) -> None:
    messages = _r18(source)
    assert len(messages) == 1
    assert "fullmatch" in messages[0]


@pytest.mark.parametrize(
    "source",
    [
        'P = re.compile("a$")\nP.fullmatch(s)\n',
        'P = re.compile(r"a\\Z")\nP.match(s)\n',
        'P = re.compile(r"a\\$")\nP.match(s)\n',
        'P = re.compile("a$", re.M)\nP.match(s)\n',
        'P = re.compile("a$", flags=re.MULTILINE | re.I)\nP.match(s)\n',
        'P = re.compile("(?m)a$")\nP.match(s)\n',
        're.match("a$", s, re.M)\n',
        'from re import M, compile\nP = compile("a$", M)\nP.match(s)\n',
        'from re import MULTILINE\nP = re.compile("a$", flags=MULTILINE)\nP.match(s)\n',
        'P = re.compile("a$")\nP.sub("", s)\n',
        'P = re.compile("a")\nP.match(s)\n',
        "other.match(s)\n",
    ],
    ids=[
        "fullmatch",
        "a-z-anchor",
        "an-escaped-dollar",
        "multiline-positional",
        "multiline-keyword",
        "multiline-inline",
        "multiline-in-re-match",
        "multiline-imported-positional",
        "multiline-imported-keyword",
        "sub",
        "no-anchor",
        "an-unknown-name",
    ],
)
def test_r18_leaves_a_whole_string_or_multiline_or_escaped_pattern_alone(source: str) -> None:
    assert _r18(source) == []


@pytest.mark.parametrize(
    "source",
    [
        'P = re.compile("a$")\nP = re.compile("b")\nP.match(s)\n',
        'P = re.compile("b")\nP = re.compile("a$")\nP.match(s)\n',
    ],
    ids=["anchored-first", "anchored-last"],
)
def test_r18_judges_a_name_bound_twice_in_either_order(source: str) -> None:
    assert len(_r18(source)) == 1


def test_r18_judges_a_non_capturing_group_as_anchored() -> None:
    assert len(_r18('P = re.compile("(?:x|y)$")\nP.match(s)\n')) == 1


@pytest.mark.parametrize(
    "path", ["tools/a.py", "harnesses/coder_eval_codex/tests/test_x.py"], ids=["a-tool", "a-plugin-test"]
)
def test_r18_judges_a_tool_and_a_plugin_test(path: str) -> None:
    assert len(_r18('re.match("a$", s)\n', path)) == 1


@pytest.mark.parametrize(
    "source",
    [
        "from m import X\nX.match(s)\n",
        'class C:\n    X = re.compile("a$")\n\n    def f(self, s):\n        return self.X.match(s)\n',
    ],
    ids=["an-imported-pattern", "an-attribute-pattern"],
)
def test_r18_cannot_see_an_imported_or_attribute_pattern(source: str) -> None:
    """A blind spot: only a name bound in the module, or a literal in the call, is judged."""
    assert _r18(source) == []


def test_r18_is_suppressed_only_with_a_reason_and_an_adr() -> None:
    reasoned = 're.match("a$", s)  # noqa: R18 reason: x docs/adr/' + "0020\n"
    assert _r18(reasoned) == []
    assert len(_r18('re.match("a$", s)  # noqa: R18\n')) == 1


def test_bindings_reads_assign_and_annotated_assign() -> None:
    tree = ast.parse("a = 1\nb: int = 2\nc: int\nx.y = 3\nd, e = 4, 5\nf = g = 6\na = 7\n")
    assert [(name, ast.unparse(value)) for name, value in bindings(tree.body)] == [
        ("a", "1"),
        ("b", "2"),
        ("f", "6"),
        ("g", "6"),
        ("a", "7"),
    ]


def _r19(source: str, path: str = "tests/unit/x/test_a.py") -> list[str]:
    return [violation.message for violation in check_source(source, path, rules=[FreshEnvKeepsSystemroot])]


_SPAWN = "subprocess.run(['x'], stdin=DEVNULL, env={'PATH': p})"


@pytest.mark.parametrize(
    "source",
    [
        f"{_SPAWN}\n",
        "subprocess.Popen(['x'], stdin=DEVNULL, env=dict(PATH=p))\n",
        "async def f():\n    await asyncio.create_subprocess_exec('x', stdin=DEVNULL, env={})\n",
        "subprocess.run(['x'], stdin=DEVNULL, env={k: v for k, v in pairs})\n",
        f"class TestA:\n    def test_a(self):\n        {_SPAWN}\n",
        f'@pytest.mark.skipif(os.name != "nt", reason="x")\ndef test_a():\n    {_SPAWN}\n',
        f'@pytest.mark.skip(reason="x")\ndef test_a():\n    pass\n\ndef test_b():\n    {_SPAWN}\n',
    ],
    ids=[
        "a-dict-display",
        "a-dict-call",
        "an-asyncio-spawn",
        "a-dict-comprehension",
        "inside-an-unskipped-class",
        "a-skip-off-windows",
        "after-a-skipped-function",
    ],
)
def test_r19_names_a_fresh_env_on_a_test_spawn(source: str) -> None:
    messages = _r19(source)
    assert len(messages) == 1
    assert "windows_environ" in messages[0]


@pytest.mark.parametrize(
    "source",
    [
        "subprocess.run(['x'], stdin=DEVNULL, env=env if os.name != 'nt' else windows_environ(env))\n",
        "subprocess.run(['x'], stdin=DEVNULL, env=windows_environ({'PATH': p}))\n",
        f'@pytest.mark.skipif(os.name != "posix" or BASH is None, reason="x")\ndef test_a():\n    {_SPAWN}\n',
        "subprocess.run(['x'], stdin=DEVNULL, env={**os.environ, 'X': '1'})\n",
        "subprocess.run(['x'], stdin=DEVNULL, env=mapping)\n",
        f'@pytest.mark.skipif(os.name == "nt", reason="x")\ndef test_a():\n    {_SPAWN}\n',
        f'@pytest.mark.skipif(os.name == "nt", reason="x")\nclass TestA:\n    def test_a(self):\n        {_SPAWN}\n',
        f'@pytest.mark.skipif(os.name == "nt", reason="x")\nclass TestA:\n    def test_a(self):\n'
        f"        def inner():\n            {_SPAWN}\n",
        f'pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="x")\n{_SPAWN}\n',
        f'@pytest.mark.skipif(not POSIX, reason="x")\ndef test_a():\n    {_SPAWN}\n',
        f'@pytest.mark.skipif(not env_host.POSIX, reason="x")\ndef test_a():\n    {_SPAWN}\n',
        f'@pytest.mark.skipif(condition=os.name == "nt", reason="x")\ndef test_a():\n    {_SPAWN}\n',
        f'@pytest.mark.skipif(os.name == "nt" or x, reason="x")\ndef test_a():\n    {_SPAWN}\n',
        f'ONLY = pytest.mark.skipif(os.name == "nt", reason="x")\n@ONLY\ndef test_a():\n    {_SPAWN}\n',
        f'ONLY: MarkDecorator = pytest.mark.skipif(os.name == "nt", reason="x")\n@ONLY\ndef test_a():\n    {_SPAWN}\n',
        f'@pytest.mark.skip(reason="x")\ndef test_a():\n    {_SPAWN}\n',
        f"pytestmark = pytest.mark.docker\n{_SPAWN}\n",
        f"pytestmark = [pytest.mark.live]\n{_SPAWN}\n",
        f"@pytest.mark.lint\ndef test_a():\n    {_SPAWN}\n",
    ],
    ids=[
        "the-windows-arm-form",
        "a-wrapped-mapping",
        "a-posix-or-skip",
        "an-inherited-environment",
        "a-name-is-a-known-miss",
        "a-windows-skip-on-the-function",
        "a-windows-skip-on-the-class",
        "a-nested-function-in-a-skipped-class",
        "a-module-pytestmark",
        "not-posix",
        "not-an-attribute-posix",
        "a-condition-keyword",
        "an-or-with-a-windows-operand",
        "a-module-alias",
        "an-annotated-module-alias",
        "a-skip",
        "a-deselected-module-mark",
        "a-deselected-mark-in-a-list",
        "a-deselected-decorator",
    ],
)
def test_r19_leaves_a_wrapped_inherited_or_skipped_spawn_alone(source: str) -> None:
    assert _r19(source) == []


def test_r19_is_suppressed_only_with_a_reason_and_an_adr() -> None:
    reasoned = f"{_SPAWN}  # noqa: R19 reason: x docs/adr/" + "0020\n"
    assert _r19(reasoned) == []
    assert len(_r19(f"{_SPAWN}  # noqa: R19\n")) == 1


def test_deselected_marks_reads_the_unit_marker() -> None:
    assert deselected_marks("X := 1\nUNIT_MARKER := not live and not gpu\n") == {"live", "gpu"}


def test_no_test_tree_violations() -> None:
    violations = check_paths(TEST_ROOTS, rules=[FreshEnvKeepsSystemroot])
    assert not violations, f"\n{len(violations)} violation(s) for R19:\n\n" + "\n".join(
        f"  {violation}" for violation in violations
    )
