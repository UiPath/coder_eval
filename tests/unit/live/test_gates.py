"""The live CI groups, ``LIVE_GROUP`` selection, `skip_unmet` and the pass floor, on a fake suite."""

from __future__ import annotations

import pytest

from tests.live.gates import GROUPS, REQUIRE_VARIABLE, skip_unmet


SUITE = {
    "test_codex_mod": """
        import pytest
        pytestmark = pytest.mark.live
        LIVE_KIND = "codex"
        def test_a():
            pass
    """,
    "test_kinds_mod": """
        import pytest
        pytestmark = pytest.mark.live
        @pytest.mark.parametrize("kind", ["pi", "claude-code"])
        def test_b(kind):
            pass
    """,
    "test_shared_mod": """
        import pytest
        pytestmark = pytest.mark.live
        def test_c():
            pass
    """,
    "test_harbor_mod": """
        import pytest
        pytestmark = pytest.mark.live
        LIVE_GROUP = "harbor"
        def test_d():
            pass
    """,
    "test_unit_mod": """
        def test_e():
            pass
    """,
}


@pytest.fixture
def inner(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> pytest.Pytester:
    monkeypatch.delenv("LIVE_GROUP", raising=False)
    monkeypatch.delenv(REQUIRE_VARIABLE, raising=False)
    pytester.makeini("[pytest]\nmarkers =\n    live: live\n")
    return pytester


def _run(pytester: pytest.Pytester, *extra: str) -> pytest.RunResult:
    return pytester.runpytest(
        "-p", "tests.live.gates", "-m", "live", "-p", "no:cacheprovider", "-p", "no:xdist", *extra
    )


def test_skip_unmet_skips_without_live_require(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(REQUIRE_VARIABLE, raising=False)
    with pytest.raises(pytest.skip.Exception, match="no KEY"):
        skip_unmet("no KEY")


def test_skip_unmet_skips_when_live_require_is_not_1(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(REQUIRE_VARIABLE, "0")
    with pytest.raises(pytest.skip.Exception):
        skip_unmet("no KEY")


def test_skip_unmet_fails_with_the_reason_under_live_require(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(REQUIRE_VARIABLE, "1")
    with pytest.raises(BaseException, match="LIVE_REQUIRE=1 and no KEY") as raised:
        skip_unmet("no KEY")
    assert raised.type is pytest.fail.Exception


@pytest.mark.parametrize(
    ("group", "selected"),
    [
        ("codex", "test_codex_mod.py::test_a"),
        ("pi", "test_kinds_mod.py::test_b[[]pi[]]"),
        ("shared", "test_shared_mod.py::test_c"),
        ("harbor", "test_harbor_mod.py::test_d"),
    ],
)
def test_live_group_keeps_the_tests_of_one_group(
    inner: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, group: str, selected: str
) -> None:
    inner.makepyfile(**SUITE)
    monkeypatch.setenv("LIVE_GROUP", group)
    result = _run(inner, "-v")
    result.assert_outcomes(passed=1, deselected=5)
    result.stdout.fnmatch_lines([f"*{selected} PASSED*"])


def test_no_live_group_keeps_every_live_test(inner: pytest.Pytester) -> None:
    inner.makepyfile(**SUITE)
    _run(inner).assert_outcomes(passed=5, deselected=1)


def test_an_unknown_live_group_is_a_usage_error_that_names_the_groups(
    inner: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    inner.makepyfile(**SUITE)
    monkeypatch.setenv("LIVE_GROUP", "nope")
    result = _run(inner)
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines([f"*LIVE_GROUP=nope names no group; the groups are {', '.join(GROUPS)}*"])


@pytest.mark.parametrize("group", [None, "codex"])
def test_a_live_test_in_no_group_is_a_usage_error_that_names_it(
    inner: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, group: str | None
) -> None:
    inner.makepyfile(
        test_alien="""
        import pytest
        pytestmark = pytest.mark.live
        @pytest.mark.parametrize("kind", ["byoa-demo"])
        def test_f(kind):
            pass
        """
    )
    if group is not None:
        monkeypatch.setenv("LIVE_GROUP", group)
    result = _run(inner)
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*in no group*test_alien.py::test_f[[]byoa-demo[]]*"])


def test_a_session_that_passed_no_test_fails_under_live_require(
    inner: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    inner.makepyfile(
        test_skips="""
        import pytest
        pytestmark = pytest.mark.live
        def test_g():
            pytest.skip("by design")
        """
    )
    monkeypatch.setenv(REQUIRE_VARIABLE, "1")
    result = _run(inner)
    result.assert_outcomes(skipped=1)
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(["*LIVE_REQUIRE=1 and no test passed*"])


def test_a_session_that_passed_a_test_passes_under_live_require(
    inner: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    inner.makepyfile(**SUITE)
    monkeypatch.setenv(REQUIRE_VARIABLE, "1")
    monkeypatch.setenv("LIVE_GROUP", "codex")
    result = _run(inner)
    result.assert_outcomes(passed=1, deselected=5)
    assert result.ret == pytest.ExitCode.OK


UNMET = """
    import pytest
    from tests.live.gates import skip_unmet
    pytestmark = pytest.mark.live
    def test_h():
        skip_unmet("no KEY")
"""


def test_an_unmet_prerequisite_fails_under_live_require(
    inner: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    inner.makepyfile(test_unmet=UNMET)
    monkeypatch.setenv(REQUIRE_VARIABLE, "1")
    result = _run(inner)
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*LIVE_REQUIRE=1 and no KEY*"])


def test_an_unmet_prerequisite_skips_without_live_require(inner: pytest.Pytester) -> None:
    inner.makepyfile(test_unmet=UNMET)
    _run(inner).assert_outcomes(skipped=1)
