"""The statistics module: replicate stats, the helpers, and non-finite inputs.

The dependency-free check reads `src/coder_eval/grading/stats.py`; the non-finite harness
enumerates the module, so a helper added later is covered without an edit here.
"""

from __future__ import annotations

import ast
import inspect
import math
import random
from pathlib import Path

import pytest

from coder_eval.grading import stats
from coder_eval.grading.stats import (
    bootstrap_mean_ci,
    cohens_d,
    mean,
    paired_t_ci,
    paired_t_test,
    stddev,
    student_t_critical,
    wilson_interval,
)


REPO_ROOT = Path(__file__).resolve().parents[3]
STATS_PATH = REPO_ROOT / "src" / "coder_eval" / "grading" / "stats.py"


# --- test_stats.py ---


class TestStatsIsDependencyFree:
    """`stats.py` must import nothing from coder_eval, directly or relatively.

    Cheaper as a unit test than a lint rule: it guards exactly one file. If it
    ever fails, the numeric core has grown a dependency and stopped being the
    thing that can be tested in isolation.
    """

    def test_no_coder_eval_import_of_any_form(self):
        source = STATS_PATH.read_text(encoding="utf-8")
        offenders: list[str] = []
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom):
                # level > 0 is a relative import (`from .x import y`).
                if node.level > 0 or (node.module or "").startswith("coder_eval"):
                    offenders.append(f"from {'.' * node.level}{node.module or ''}")
            elif isinstance(node, ast.Import):
                offenders += [a.name for a in node.names if a.name.startswith("coder_eval")]
        assert not offenders, f"stats.py must stay dependency-free, found: {offenders}"


class TestDependencyFreeBehaviourIsReal:
    """A smoke check that the extracted module actually computes.

    Deliberately thin: `test_replicate_stats.py` and `test_experiment_reports.py`
    own the numeric coverage, and duplicating it here would mean two places to
    update per formula. What this file exists for is the invariant above.
    """

    def test_the_module_computes_without_any_coder_eval_import(self):
        assert mean([1.0, 2.0, 3.0]) == 2.0
        assert stddev([1.0, 2.0, 3.0]) == 1.0


# --- test_stats_nonfinite.py ---

_PASSTHROUGH_HELPERS = {"mean", "stddev"}

_NAN = float("nan")
_INF = float("inf")


def _numeric_helpers():
    """Public coder_eval.stats functions whose parameters are all floats / float lists."""
    for name, fn in vars(stats).items():
        if name.startswith("_") or name in _PASSTHROUGH_HELPERS or not inspect.isfunction(fn):
            continue
        if fn.__module__ != stats.__name__:
            continue
        hints = inspect.get_annotations(fn, eval_str=True)
        params = inspect.signature(fn).parameters
        annotations = [hints.get(p) for p in params]
        if annotations and all(ann is float or ann == list[float] for ann in annotations):
            yield name, fn, params, hints


def _bad_args(params, hints, bad_value):
    args = []
    for name in params:
        args.append([1.0, bad_value] if hints.get(name) == list[float] else bad_value)
    return args


def _floats_in(value):
    if isinstance(value, float):
        yield value
    elif isinstance(value, tuple):
        for item in value:
            yield from _floats_in(item)


@pytest.mark.parametrize("bad_value", [_NAN, _INF, -_INF], ids=["nan", "inf", "-inf"])
def test_no_public_numeric_helper_returns_nan(bad_value):
    """Non-finite input must yield None, a finite number, or an explicit ValueError."""
    checked = []
    for name, fn, params, hints in _numeric_helpers():
        checked.append(name)
        try:
            result = fn(*_bad_args(params, hints, bad_value))
        except ValueError:
            continue  # refusing explicitly is a valid response
        for f in _floats_in(result):
            assert not math.isnan(f), f"{name} returned NaN for {bad_value} input"

    # Guard the guard: if the discovery filter silently matches nothing, the test
    # above would pass vacuously.
    assert {"welch_t_test", "paired_t_test", "paired_t_ci", "student_t_two_tailed_p"} <= set(checked)


# --- test_replicate_stats.py ---


class TestBootstrapMeanCi:
    def test_empty_returns_triple_zero(self):
        assert bootstrap_mean_ci([]) == (0.0, 0.0, 0.0)

    def test_single_value_returns_triple(self):
        assert bootstrap_mean_ci([0.7]) == (0.7, 0.7, 0.7)

    @pytest.mark.parametrize("confidence", [-1.0, 0.0, 1.0, 1.1])
    def test_confidence_outside_unit_interval_raises(self, confidence):
        """Out-of-domain confidence must refuse, not return a wrong-width interval."""
        with pytest.raises(ValueError, match="confidence must be in"):
            bootstrap_mean_ci([0.1, 0.5, 0.9], confidence=confidence)

    def test_non_positive_n_resamples_raises(self):
        with pytest.raises(ValueError, match="n_resamples must be"):
            bootstrap_mean_ci([0.1, 0.5, 0.9], n_resamples=0)

    def test_mean_is_correct(self):
        m, _lo, _hi = bootstrap_mean_ci([0.0, 1.0])
        assert abs(m - 0.5) < 1e-9

    def test_ci_contains_mean_for_uniform(self):
        # [0.0]*50 + [1.0]*50 has mean 0.5; CI should contain 0.5
        values = [0.0] * 50 + [1.0] * 50
        m, lo, hi = bootstrap_mean_ci(values)
        assert lo <= m <= hi

    def test_is_deterministic(self):
        values = [float(i) / 9.0 for i in range(10)]
        result1 = bootstrap_mean_ci(values)
        result2 = bootstrap_mean_ci(values)
        assert result1 == result2

    def test_different_seeds_may_differ(self):
        values = [0.0] * 5 + [1.0] * 5
        r0 = bootstrap_mean_ci(values, seed=0)
        r1 = bootstrap_mean_ci(values, seed=1)
        # CIs might be different with different seeds (not guaranteed, but likely for this input)
        # At minimum, means are the same
        assert abs(r0[0] - r1[0]) < 1e-9

    def test_tight_ci_for_constant_input(self):
        values = [0.8] * 20
        m, lo, hi = bootstrap_mean_ci(values)
        assert abs(m - 0.8) < 1e-9
        assert abs(lo - 0.8) < 1e-9
        assert abs(hi - 0.8) < 1e-9

    def test_lo_le_mean_le_hi(self):
        values = [0.1, 0.3, 0.5, 0.7, 0.9, 0.2, 0.4, 0.6, 0.8, 1.0]
        m, lo, hi = bootstrap_mean_ci(values)
        assert lo <= m <= hi


class TestWilsonInterval:
    def test_zero_n_returns_zero_tuple(self):
        assert wilson_interval(0, 0) == (0.0, 0.0)

    def test_all_failures_low_near_zero(self):
        lo, hi = wilson_interval(0, 10)
        assert lo < 1e-10  # clamped to ~0; exact value depends on floating-point z
        assert hi > 0.0

    def test_all_successes_high_near_one(self):
        lo, hi = wilson_interval(10, 10)
        assert hi > 1.0 - 1e-10  # clamped to ~1; exact value depends on floating-point z
        assert lo < 1.0

    def test_half_half_roughly_symmetric(self):
        lo, hi = wilson_interval(5, 10)
        # Should be roughly (0.24, 0.76) per Wilson formula
        assert 0.20 < lo < 0.30
        assert 0.70 < hi < 0.80

    def test_interval_contains_true_rate(self):
        lo, hi = wilson_interval(7, 10)
        assert lo <= 0.7 <= hi

    def test_bounds_clamped_to_unit_interval(self):
        lo, hi = wilson_interval(1, 1)
        assert 0.0 <= lo <= 1.0
        assert 0.0 <= hi <= 1.0


class TestPairedTCi:
    """The Student-t paired interval that replaced the percentile bootstrap — it
    shares a distribution with paired_t_test, so the two always agree about 0."""

    def test_none_on_invalid_input(self):
        assert paired_t_ci([1.0, 2.0], [1.0]) is None
        assert paired_t_ci([1.0], [0.5]) is None
        assert paired_t_ci([], []) is None
        assert paired_t_ci([1.0, float("nan")], [0.5, 0.5]) is None

    def test_zero_variance_shift_is_a_point_interval(self):
        result = paired_t_ci([1.0] * 20, [0.5] * 20)
        assert result is not None
        mean_diff, lo, hi = result
        assert abs(mean_diff - 0.5) < 1e-12
        # Every diff identical ⇒ sd = 0 ⇒ the interval collapses onto the mean.
        assert (lo, hi) == (0.5, 0.5)

    def test_ci_contains_diff_and_is_symmetric(self):
        a = [0.3, 0.5, 0.9, 0.2, 0.7]
        b = [0.2, 0.55, 0.6, 0.3, 0.5]
        result = paired_t_ci(a, b)
        assert result is not None
        mean_diff, lo, hi = result
        assert lo <= mean_diff <= hi
        assert abs((mean_diff - lo) - (hi - mean_diff)) < 1e-12

    def test_agrees_with_paired_t_test_about_zero(self):
        """The interval excludes 0 exactly when the p-value is below alpha."""
        for a, b in (
            ([0.9, 0.5, 0.8, 0.7, 0.95], [0.7, 0.55, 0.6, 0.72, 0.8]),  # p = 0.153, not significant
            ([0.9, 0.85, 0.95, 0.8, 0.9], [0.2, 0.25, 0.15, 0.3, 0.2]),  # strongly significant
        ):
            ci = paired_t_ci(a, b, confidence=0.95)
            p = paired_t_test(a, b)
            assert ci is not None
            assert p is not None
            _, lo, hi = ci
            excludes_zero = lo > 0 or hi < 0
            assert excludes_zero == (p < 0.05)


class TestStudentTCritical:
    def test_matches_t_table(self):
        assert abs(student_t_critical(0.95, 4) - 2.776) < 1e-3
        assert abs(student_t_critical(0.95, 10) - 2.228) < 1e-3
        assert abs(student_t_critical(0.99, 10) - 3.169) < 1e-3

    def test_converges_to_normal_at_large_df(self):
        assert abs(student_t_critical(0.95, 1e7) - 1.959964) < 1e-4

    def test_rejects_confidence_outside_unit_interval(self):
        with pytest.raises(ValueError, match="confidence must be in"):
            student_t_critical(1.0, 5)

    def test_degenerate_df_is_infinite(self):
        assert student_t_critical(0.95, 0) == float("inf")


class TestCohensD:
    def test_none_on_length_mismatch(self):
        assert cohens_d([1.0, 2.0], [1.0]) is None

    def test_none_on_single_pair(self):
        assert cohens_d([1.0], [0.5]) is None

    def test_none_on_zero_variance(self):
        # When all diffs are the same, stddev=0 → return None
        a = [1.0, 1.0, 1.0]
        b = [0.5, 0.5, 0.5]
        assert cohens_d(a, b) is None

    def test_positive_d_when_a_greater(self):
        a = [1.0, 0.9, 1.0, 0.95, 1.0]
        b = [0.5, 0.4, 0.6, 0.5, 0.55]
        d = cohens_d(a, b)
        assert d is not None
        assert d > 0

    def test_negative_d_when_b_greater(self):
        # Need non-constant diffs for stddev > 0

        rng = random.Random(42)  # noqa: S311 — a seeded fixture, not a secret
        a = [0.3 + rng.gauss(0, 0.05) for _ in range(20)]
        b = [0.8 + rng.gauss(0, 0.05) for _ in range(20)]
        d = cohens_d(a, b)
        assert d is not None
        assert d < 0

    def test_known_analytic_value(self):
        # diffs = [1.0, -1.0, 1.0, -1.0]  mean=0, stddev=~1.1547 → d≈0
        a = [1.0, 0.0, 1.0, 0.0]
        b = [0.0, 1.0, 0.0, 1.0]
        d = cohens_d(a, b)
        # mean(diffs)=0 → d=0/s=0
        assert d is not None
        assert abs(d) < 1e-9

    def test_large_effect_gives_large_d(self):
        # All same diff of 1.0 → stddev of diffs=0 → None
        # Use near-constant diffs instead

        rng = random.Random(42)  # noqa: S311 — a seeded fixture, not a secret
        diffs = [1.0 + rng.gauss(0, 0.01) for _ in range(30)]
        a = [0.0 + d for d in diffs]
        b = [0.0] * 30
        d = cohens_d(a, b)
        assert d is not None
        assert d > 50  # very large effect


# --- test_experiment_reports.py::TestStatisticalHelpers ---


class TestStatisticalHelpers:
    """Tests for the statistical helper functions."""

    def test_welch_t_test_identical_groups(self):
        """Identical groups should produce p-value of 1.0."""
        from coder_eval.grading.stats import welch_t_test

        p = welch_t_test([1.0, 2.0, 3.0], [1.0, 2.0, 3.0])
        assert p is not None
        assert p == 1.0

    def test_welch_t_test_different_groups(self):
        """Very different groups should produce low p-value."""
        from coder_eval.grading.stats import welch_t_test

        p = welch_t_test([1.0, 1.1, 0.9, 1.0, 1.05], [5.0, 5.1, 4.9, 5.0, 5.05])
        assert p is not None
        assert p < 0.001

    def test_welch_t_test_insufficient_data(self):
        """Single observation per group should return None."""
        from coder_eval.grading.stats import welch_t_test

        assert welch_t_test([1.0], [2.0]) is None

    def test_welch_t_test_exact_reference_value(self):
        """Exact Student-t p-value, cross-checked against scipy ttest_ind(equal_var=False)."""
        from coder_eval.grading.stats import welch_t_test

        # Equal variances 2.5, n=5 each ⇒ t=1.0, Welch-Satterthwaite df=8.
        p = welch_t_test([1.0, 2.0, 3.0, 4.0, 5.0], [2.0, 3.0, 4.0, 5.0, 6.0])
        assert p is not None
        assert abs(p - 0.34659) < 5e-4

    def test_welch_t_test_zero_variance_different_means(self):
        """Zero variance in both groups: deterministic difference ⇒ 0.0, identical ⇒ 1.0."""
        from coder_eval.grading.stats import welch_t_test

        assert welch_t_test([1.0, 1.0], [2.0, 2.0]) == 0.0
        assert welch_t_test([1.0, 1.0], [1.0, 1.0]) == 1.0

    def test_student_t_two_tailed_p_small_df_not_normal(self):
        """Small df must use t tails, not normal ones — the regression sensor for the old bug."""
        from coder_eval.grading.stats import student_t_two_tailed_p

        p = student_t_two_tailed_p(2.5, 4.0)
        assert abs(p - 0.06677) < 5e-4
        # The old normal approximation reported 0.0124 here — falsely significant.
        assert p > 0.05

    def test_student_t_two_tailed_p_critical_values(self):
        """Round-trip the standard t-table critical values."""
        from coder_eval.grading.stats import student_t_two_tailed_p

        assert abs(student_t_two_tailed_p(2.776, 4.0) - 0.05) < 1e-3
        assert abs(student_t_two_tailed_p(2.228, 10.0) - 0.05) < 1e-3
        assert abs(student_t_two_tailed_p(0.0, 7.0) - 1.0) < 1e-12
        # Degenerate df is not reachable through the t-tests, but the helper stays total.
        assert student_t_two_tailed_p(1.0, 0.0) == 1.0

    def test_student_t_two_tailed_p_large_df_matches_normal(self):
        """At huge df the t distribution converges to the normal."""
        import statistics

        from coder_eval.grading.stats import student_t_two_tailed_p

        normal_p = 2.0 * statistics.NormalDist().cdf(-1.96)
        assert abs(student_t_two_tailed_p(1.96, 1e6) - normal_p) < 1e-5

    def test_regularized_incomplete_beta_closed_forms(self):
        """I_x(a,b) against the closed forms it has for b=1, a=1, and the symmetric point."""
        from coder_eval.grading.stats import regularized_incomplete_beta

        assert abs(regularized_incomplete_beta(2.0, 1.0, 0.3) - 0.3**2) < 1e-10
        assert abs(regularized_incomplete_beta(1.0, 3.0, 0.4) - (1.0 - 0.6**3)) < 1e-10
        assert abs(regularized_incomplete_beta(5.0, 5.0, 0.5) - 0.5) < 1e-10
        assert regularized_incomplete_beta(2.0, 3.0, 0.0) == 0.0
        assert regularized_incomplete_beta(2.0, 3.0, 1.0) == 1.0

    def test_paired_t_test_exact_reference_value(self):
        """Exact paired-t p-value, cross-checked against scipy ttest_rel."""
        from coder_eval.grading.stats import paired_t_test, welch_t_test

        a = [0.9, 0.5, 0.8, 0.7, 0.95]
        b = [0.7, 0.55, 0.6, 0.72, 0.8]
        p_paired = paired_t_test(a, b)
        assert p_paired is not None
        assert abs(p_paired - 0.15273) < 5e-4
        # On positively correlated pairs like these, pairing is the sharper test —
        # but that is a property of this data, not a guarantee (it loses df).
        p_welch = welch_t_test(a, b)
        assert p_welch is not None
        assert p_paired < p_welch

    def test_paired_t_test_constant_shift_and_identical(self):
        """Zero-sd differences: deterministic shift ⇒ 0.0, identical lists ⇒ 1.0."""
        from coder_eval.grading.stats import paired_t_test

        assert paired_t_test([1.0, 2.0, 3.0, 4.0, 5.0], [2.0, 3.0, 4.0, 5.0, 6.0]) == 0.0
        assert paired_t_test([1.0, 2.0, 3.0], [1.0, 2.0, 3.0]) == 1.0

    def test_paired_t_test_invalid_input(self):
        """Length mismatch or fewer than 2 pairs returns None."""
        from coder_eval.grading.stats import paired_t_test

        assert paired_t_test([1.0, 2.0], [1.0]) is None
        assert paired_t_test([1.0], [2.0]) is None

    def test_non_finite_inputs_never_report_significance(self):
        """NaN/inf must not produce a fabricated p-value — fail closed, never significant."""
        from coder_eval.grading.stats import paired_t_test, student_t_two_tailed_p, welch_t_test

        nan, inf = float("nan"), float("inf")
        assert student_t_two_tailed_p(nan, 4.0) == 1.0
        assert student_t_two_tailed_p(2.5, nan) == 1.0
        assert student_t_two_tailed_p(inf, 4.0) == 1.0
        assert welch_t_test([1.0, nan], [2.0, 3.0]) is None
        assert paired_t_test([1.0, nan], [2.0, 3.0]) is None
        assert welch_t_test([1.0, inf], [2.0, 3.0]) is None

    def test_mean_and_stddev(self):
        """Basic mean and stddev calculations."""
        from coder_eval.grading.stats import mean, stddev

        assert mean([1.0, 2.0, 3.0]) == 2.0
        assert abs(stddev([1.0, 2.0, 3.0]) - 1.0) < 1e-10
        assert stddev([5.0]) == 0.0  # Single value
