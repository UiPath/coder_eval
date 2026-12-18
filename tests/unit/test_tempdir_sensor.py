"""The root sensor: a test that leaves an entry in the temp directory fails, and nothing else does."""

from __future__ import annotations

from pathlib import Path

import pytest


ROOT_CONFTEST = Path(__file__).resolve().parents[2] / "conftest.py"


@pytest.fixture
def inner(pytester: pytest.Pytester) -> pytest.Pytester:
    pytester.makeini("[pytest]\nasyncio_mode = auto\nasyncio_default_fixture_loop_scope = function\n")
    pytester.makeconftest(ROOT_CONFTEST.read_text(encoding="utf-8"))
    return pytester


def test_a_test_that_leaves_a_directory_errors_and_names_it(inner: pytest.Pytester) -> None:
    inner.makepyfile(
        """
        import tempfile

        def test_leaks():
            tempfile.mkdtemp(prefix="coder_eval_left_")
        """
    )
    result = inner.runpytest("-p", "no:xdist")
    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(["*left 1 entries in the temp directory*coder_eval_left_*"])


def test_a_test_that_removes_what_it_made_passes(inner: pytest.Pytester) -> None:
    inner.makepyfile(
        """
        import shutil
        import tempfile

        def test_cleans_up():
            shutil.rmtree(tempfile.mkdtemp())
        """
    )
    inner.runpytest("-p", "no:xdist").assert_outcomes(passed=1)


def test_a_failed_test_gets_no_second_error(inner: pytest.Pytester) -> None:
    inner.makepyfile(
        """
        import tempfile

        def test_fails_and_leaks():
            tempfile.mkdtemp()
            assert False
        """
    )
    inner.runpytest("-p", "no:xdist").assert_outcomes(failed=1, errors=0)


def test_an_xfail_test_gets_no_second_error(inner: pytest.Pytester) -> None:
    inner.makepyfile(
        """
        import tempfile

        import pytest

        @pytest.mark.xfail(reason="known")
        def test_xfails_and_leaks():
            tempfile.mkdtemp()
            raise RuntimeError("known")
        """
    )
    inner.runpytest("-p", "no:xdist").assert_outcomes(xfailed=1, errors=0)


def test_the_temp_directory_is_per_test_and_restored_after_it(inner: pytest.Pytester) -> None:
    inner.makepyfile(
        """
        import tempfile

        BEFORE = tempfile.tempdir
        PLATFORM = tempfile.gettempdir()

        def test_reads_its_own_directory():
            assert tempfile.gettempdir() != PLATFORM

        def test_runs_after_it():
            pass

        def teardown_module():
            assert tempfile.tempdir == BEFORE
        """
    )
    inner.runpytest("-p", "no:xdist").assert_outcomes(passed=2)


def test_a_file_in_tmp_path_is_not_a_leak(inner: pytest.Pytester) -> None:
    inner.makepyfile(
        """
        def test_writes_tmp_path(tmp_path):
            (tmp_path / "kept.txt").write_text("on purpose", encoding="utf-8")
        """
    )
    inner.runpytest("-p", "no:xdist").assert_outcomes(passed=1)
