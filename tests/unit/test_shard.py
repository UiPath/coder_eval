"""`--shard I/N` keeps one of N disjoint parts of the collected tests (ADR 0020#ci-gate-runs-parallel)."""

from __future__ import annotations

import pytest

from tests.shard import shard_of


PARAMETRIZED = "test_param.py::test_each"


@pytest.fixture
def inner(pytester: pytest.Pytester) -> pytest.Pytester:
    pytester.makeini("[pytest]\n")
    for module in range(4):
        pytester.makepyfile(**{f"test_plain_{module}": "\n".join(f"def test_{n}(): pass" for n in range(10))})
    pytester.makepyfile(
        test_param="""
        import pytest

        @pytest.mark.parametrize("value", range(10))
        def test_each(value):
            pass
        """
    )
    return pytester


def _collected(pytester: pytest.Pytester, *extra: str) -> set[str]:
    result = pytester.runpytest(
        "--collect-only", "-q", "-p", "tests.shard", "-p", "no:xdist", "-p", "no:cacheprovider", *extra
    )
    return {line for line in result.outlines if "::" in line}


def test_the_shards_partition_the_collected_tests(inner: pytest.Pytester) -> None:
    whole = _collected(inner)
    assert len(whole) == 50
    for count in (1, 2, 3, 5):
        parts = [_collected(inner, f"--shard={index}/{count}") for index in range(count)]
        assert sum(len(part) for part in parts) == len(whole), count
        assert set().union(*parts) == whole, count


def test_the_cases_of_one_test_function_stay_in_one_shard(inner: pytest.Pytester) -> None:
    holding = [
        index
        for index in range(3)
        if any(node.startswith(PARAMETRIZED) for node in _collected(inner, f"--shard={index}/3"))
    ]
    assert len(holding) == 1
    assert len([node for node in _collected(inner, f"--shard={holding[0]}/3") if node.startswith(PARAMETRIZED)]) == 10
    assert shard_of("t.py::test_a[1]", 7) == shard_of("t.py::test_a", 7)


@pytest.mark.parametrize("value", ["3/3", "1/0", "a/b", "1", "-1/3", "0/3/4", " 0/3", "00/3"])
def test_a_bad_shard_is_a_usage_error(inner: pytest.Pytester, value: str) -> None:
    result = inner.runpytest("--collect-only", "-p", "tests.shard", "-p", "no:xdist", f"--shard={value}")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "--shard" in result.stderr.str()
    assert "is not I/N with 0 <= I < N" in result.stderr.str()
