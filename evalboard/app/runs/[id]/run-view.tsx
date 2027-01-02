"use client";

import { usePathname, useSearchParams } from "next/navigation";
import { useCallback, useMemo, useState } from "react";
import type { ActivationScore, TaskResultSummary } from "@/lib/runs";
import type { ReviewIndexEntry } from "@/lib/reviews-types";
import { fmtDuration, humanizeTaskId } from "@/lib/format";
import { passBarClass, passClass } from "@/lib/pass-rate";
import {
    assertNever,
    perTaskGradedCounts,
    perTaskPassCounts,
    statusCategory,
} from "@/lib/status";
import {
    DEFAULT_VARIANT_ID,
    taskVariantKey,
    variantsOf,
} from "@/lib/variants";
import { taskCarriesRepoTag } from "@/lib/tags";
import { ChipLegend } from "@/app/_overview/tag-rail";
import { CollapsibleRail } from "@/app/_components/collapsible-rail";
import { ActivationCard } from "./activation-card";
import { ChipButton } from "./chips";
import { TaskGrid } from "./task-grid";

const TOP_N_TAGS = 10;
const TOP_N_SKILLS = 20;

function percentile(values: number[], p: number): number | null {
    if (values.length === 0) return null;
    const sorted = [...values].sort((a, b) => a - b);
    // Linear interpolation between closest ranks.
    const idx = (sorted.length - 1) * p;
    const lo = Math.floor(idx);
    const hi = Math.ceil(idx);
    if (lo === hi) return sorted[lo];
    return sorted[lo] + (sorted[hi] - sorted[lo]) * (idx - lo);
}

export interface RunMetrics {
    total: number;
    passed: number;
    failed: number;
    errored: number;
    // Rows that ran but were never scored (`coder-eval execute`). Excluded from
    // both sides of `pct`, so a fully ungraded run reports 0 of 0 and no rate.
    ungraded: number;
    // `total - ungraded`: the pass-rate denominator. Carried on the metrics
    // rather than re-derived at each tile — the tile used to divide by `graded`
    // while LABELLING the result `passed / total`, so 8 of 10 graded beside 2
    // ungraded rendered "80%  8 / 12".
    graded: number;
    failedTotal: number;
    // null when nothing was measured: no graded row, or only rows of unmeasured
    // variants. The counts stay, as `tasks_graded` does in the roll-ups.
    pct: number | null;
    // Per-task view of pass rate for repeated runs: distinct task_ids, and how
    // many had AT LEAST ONE passing replicate. `taskTotal < graded` iff a
    // task has more than one graded replicate; when equal these mirror graded/passed and
    // the UI shows the plain per-replicate rate unchanged.
    taskTotal: number;
    taskPassed: number;
    // `taskPassed / taskTotal` as a percent, null when `pct` is.
    taskPct: number | null;
    // Tasks with NO passing replicate. `taskTotal - taskPassed`; used by the
    // Failed tile so it stays in the same per-task units as the pass rate on
    // repeated runs.
    taskFailed: number;
    cost: number | null;
    costP50: number | null;
    costP90: number | null;
    agentSeconds: number | null;
    agentSecondsP50: number | null;
    agentSecondsP90: number | null;
}

// Aggregate run-level metrics from a set of task rows. Status categorization is
// centralized in lib/status.ts and mirrors coder_eval FinalStatus.category.
//
// Mature-skipped tasks are carried forward as passes (so they count toward
// total / passed / pct) but never ran this run. Their 0 cost / 0 duration would
// deflate the totals and drag p50/p90 toward zero, so they are excluded from
// both the cost/duration totals and the percentile samples — every cost and
// duration figure reflects only the tasks that actually executed. Mirrors the
// same exclusion in lib/trends.ts::aggregate.
export function computeRunMetrics(tasks: TaskResultSummary[]): RunMetrics {
    const total = tasks.length;
    let passed = 0;
    let failed = 0;
    let errored = 0;
    let ungraded = 0;
    let cost = 0;
    let agentSum = 0;
    const costSamples: number[] = [];
    const agentSamples: number[] = [];
    for (const t of tasks) {
        // A `switch` with an assertNever default, not an if/else chain with a
        // catch-all `else failed++`. That chain is what made adding "ungraded"
        // a SILENT change: anything not a pass or an error was counted as a
        // failure and kept in the denominator, and no compiler saw it. With
        // this shape a fifth StatusCategory fails `tsc --noEmit` right here.
        const cat = statusCategory(t.status);
        switch (cat) {
            case "passed":
                passed++;
                break;
            case "error":
                errored++;
                break;
            case "ungraded":
                // Never scored, so it leaves BOTH sides of the rate.
                ungraded++;
                break;
            case "failed":
            case "unknown":
                failed++;
                break;
            default:
                assertNever(cat);
        }
        if (t.matureSkipped) continue;
        if (t.totalCostUsd != null) {
            cost += t.totalCostUsd;
            costSamples.push(t.totalCostUsd);
        }
        if (t.agentSeconds != null) {
            agentSum += t.agentSeconds;
            agentSamples.push(t.agentSeconds);
        }
    }
    const graded = total - ungraded;
    const measured = perTaskGradedCounts(tasks).size > 0;
    return {
        total,
        passed,
        failed,
        errored,
        ungraded,
        graded,
        failedTotal: failed + errored,
        pct: measured ? (passed / graded) * 100 : null,
        ...(() => {
            // Per-task rollup (any replicate passed → task passed) via the shared
            // helper, so the run tile and the grid badge apply the same rule.
            // perTaskPassCounts already drops ungraded replicates, so a task
            // whose replicates were all ungraded is absent from the map — which
            // is what keeps it out of BOTH taskTotal and taskPassed.
            const perTask = perTaskPassCounts(tasks);
            const taskPassed = [...perTask.values()].filter((n) => n > 0).length;
            return {
                taskTotal: perTask.size,
                taskPassed,
                taskPct: measured ? (taskPassed / perTask.size) * 100 : null,
                taskFailed: perTask.size - taskPassed,
            };
        })(),
        cost: costSamples.length ? cost : null,
        costP50: percentile(costSamples, 0.5),
        costP90: percentile(costSamples, 0.9),
        agentSeconds: agentSamples.length ? agentSum : null,
        agentSecondsP50: percentile(agentSamples, 0.5),
        agentSecondsP90: percentile(agentSamples, 0.9),
    };
}

// Per-arm rollup for a run that declares `variants:`. Reuses computeRunMetrics so
// an arm's numbers come from exactly the same code as a single-arm run's.
export function computeVariantMetrics(
    tasks: TaskResultSummary[],
): { variantId: string; metrics: RunMetrics }[] {
    const ids = variantsOf(tasks);
    if (ids.length < 2) return [];
    return ids.map((variantId) => ({
        variantId,
        metrics: computeRunMetrics(
            tasks.filter(
                (t) => (t.variantId ?? DEFAULT_VARIANT_ID) === variantId,
            ),
        ),
    }));
}

function parseTagsParam(raw: string | null): string[] {
    if (!raw) return [];
    return raw
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
}

function Metric({
    label,
    value,
    sub,
    valueClass = "text-gray-900",
}: {
    label: string;
    value: string;
    sub?: string;
    valueClass?: string;
}) {
    return (
        <div className="bg-white border border-gray-200 rounded-lg p-4">
            <div className="text-xs text-gray-500 uppercase tracking-wide">
                {label}
            </div>
            <div
                className={`text-2xl font-semibold mt-1 tabular-nums ${valueClass}`}
            >
                {value}
            </div>
            {sub && (
                <div className="text-xs text-gray-500 tabular-nums mt-0.5">
                    {sub}
                </div>
            )}
        </div>
    );
}

function VariantFilter({
    variants,
    selected,
    onSelect,
}: {
    variants: string[];
    selected: string | null;
    onSelect: (variant: string | null) => void;
}) {
    return (
        <div
            className="flex flex-wrap items-center gap-1.5"
            role="group"
            aria-label="Filter by variant"
        >
            <span className="text-xs text-gray-500 uppercase tracking-wide mr-1">
                Variant
            </span>
            {[null, ...variants].map((v) => {
                const active = v === selected;
                return (
                    <button
                        key={v === null ? "all:" : `v:${v}`}
                        type="button"
                        aria-pressed={active}
                        onClick={() => onSelect(v)}
                        className={`font-mono text-xs px-2 py-0.5 rounded border transition-colors ${
                            active
                                ? "bg-studio-blue text-white border-studio-blue"
                                : "bg-white text-gray-600 border-gray-200 hover:bg-gray-50"
                        }`}
                    >
                        {v ?? "all"}
                    </button>
                );
            })}
        </div>
    );
}

// Replaces the pooled number inside the Pass rate tile: a blended rate averages
// configurations that were deliberately made to differ, and moves when the arms
// are merely reordered. Spend and time keep their pooled totals instead, since a
// run's cost is true however many arms produced it.
//
// Arms sit side by side because the tile is already double width; stacking them
// made it the tallest thing in the row and stretched its neighbours.
//
// No significance test on purpose — that lives in experiment.md. "spread" states
// the observed gap and claims nothing about it.

const fmtRate = (pct: number | null) =>
    pct == null ? "—" : `${pct.toFixed(0)}%`;

function PassRateByVariant({
    rows,
}: {
    rows: { variantId: string; metrics: RunMetrics }[];
}) {
    return (
        <div className="mt-1 grid grid-cols-1 sm:grid-cols-2 gap-x-6 gap-y-3">
            {rows.map(({ variantId, metrics: m }) => {
                // Per-TASK rate, matching the single-arm tile's rule (a task
                // passes if any replicate passed). Equals the per-row rate on a
                // run without repeats.
                const pct = m.taskPct;
                return (
                    <div key={variantId}>
                        <div className="flex items-baseline gap-2">
                            <span className="font-mono text-xs text-gray-500 shrink-0">
                                {variantId}
                            </span>
                            <span
                                className={`text-2xl font-semibold tabular-nums ${passClass(pct)}`}
                            >
                                {fmtRate(pct)}
                            </span>
                            <span className="text-xs text-gray-500 tabular-nums">
                                {m.taskPassed} / {m.taskTotal}
                            </span>
                        </div>
                        <div className="mt-2 h-2 bg-gray-100 rounded-full overflow-hidden">
                            <div
                                className={`h-full ${passBarClass(pct)}`}
                                style={{ width: `${pct ?? 0}%` }}
                            />
                        </div>
                    </div>
                );
            })}
        </div>
    );
}

// The same quantity split by arm, for a pooled tile's sub-line. Arms missing the
// value are dropped rather than rendered as a dash.
export function variantSub(
    rows: { variantId: string; metrics: RunMetrics }[],
    pick: (m: RunMetrics) => string | null,
): string | undefined {
    const parts: string[] = [];
    for (const { variantId, metrics } of rows) {
        const v = pick(metrics);
        if (v != null) parts.push(`${variantId} ${v}`);
    }
    return parts.length ? parts.join(" · ") : undefined;
}

export function RunView({
    runId,
    tasks,
    activation,
    reviewsByTask,
    reviewTagCounts,
    matureSourceRuns,
    isInternal = false,
    sourceId,
}: {
    runId: string;
    tasks: TaskResultSummary[];
    // Run-level activation rollup; null on runs without an activation suite, in
    // which case the metrics grid has one fewer card.
    activation?: ActivationScore | null;
    reviewsByTask?: Map<string, ReviewIndexEntry>;
    reviewTagCounts?: { tag: string; count: number }[];
    // taskId → the earlier run where a mature-skipped task last executed, so its
    // grid row links out to that run's detail (see TaskGrid / TaskIdCell).
    matureSourceRuns?: Record<string, string>;
    // Edition gate (passed from the server page — process.env isn't readable in
    // this client component). Internal-only surfaces fall back to hidden.
    isInternal?: boolean;
    // Container this run came from. Every href built below carries it so a
    // Scribe run's links don't land on a same-id skills run. REQUIRED, unlike
    // the reader-side `source` defaults (which exist for URL back-compat):
    // omitting it here is silent — withSource returns the href untouched and
    // the links quietly point at the default source — so let tsc catch it at
    // the one call site instead.
    sourceId: string;
}) {
    const pathname = usePathname();
    const searchParams = useSearchParams();

    const selectedTags = useMemo(
        () => parseTagsParam(searchParams.get("tags")),
        [searchParams],
    );
    const selectedSet = useMemo(() => new Set(selectedTags), [selectedTags]);

    const selectedReviewTags = useMemo(
        () => parseTagsParam(searchParams.get("rtags")),
        [searchParams],
    );
    const selectedReviewSet = useMemo(
        () => new Set(selectedReviewTags),
        [selectedReviewTags],
    );

    const q = searchParams.get("q") ?? "";
    const [showAllTags, setShowAllTags] = useState(false);

    const allVariants = useMemo(() => variantsOf(tasks), [tasks]);
    const rawVariant = searchParams.get("variant");
    const selectedVariant =
        allVariants.length > 1 && rawVariant && allVariants.includes(rawVariant)
            ? rawVariant
            : null;

    // Commit a filter change to the URL WITHOUT a server round-trip.
    //
    // Every reader of `tags` / `rtags` / `q` on this page is client-side (see
    // `filtered` below); the server component reads only `src`. So
    // `router.replace` bought nothing and cost a full re-render of a
    // force-dynamic route to return markup this component recomputes anyway.
    //
    // The native History API keeps the URL shareable and the back button
    // working; Next syncs `useSearchParams` off pushState/replaceState, so this
    // component still re-renders. `replaceState` (not `push`) preserves the old
    // behavior of not stacking a history entry per chip click.
    const setSearchParams = useCallback(
        (params: URLSearchParams) => {
            const qs = params.toString();
            window.history.replaceState(
                null,
                "",
                qs ? `${pathname}?${qs}` : pathname,
            );
        },
        [pathname],
    );

    const updateParam = useCallback(
        (key: string, next: string[]) => {
            // Read the live URL on commit so a concurrent debounced write
            // from SearchBox doesn't clobber this update (or vice versa).
            const params = new URLSearchParams(window.location.search);
            if (next.length === 0) params.delete(key);
            else params.set(key, next.join(","));
            setSearchParams(params);
        },
        [setSearchParams],
    );

    const toggleTag = useCallback(
        (tag: string) => {
            updateParam(
                "tags",
                selectedSet.has(tag)
                    ? selectedTags.filter((t) => t !== tag)
                    : [...selectedTags, tag],
            );
        },
        [selectedSet, selectedTags, updateParam],
    );

    const toggleReviewTag = useCallback(
        (tag: string) => {
            updateParam(
                "rtags",
                selectedReviewSet.has(tag)
                    ? selectedReviewTags.filter((t) => t !== tag)
                    : [...selectedReviewTags, tag],
            );
        },
        [selectedReviewSet, selectedReviewTags, updateParam],
    );

    const selectVariant = useCallback(
        (variant: string | null) => {
            const params = new URLSearchParams(window.location.search);
            if (variant == null) params.delete("variant");
            else params.set("variant", variant);
            setSearchParams(params);
        },
        [setSearchParams],
    );

    const clearAll = useCallback(() => {
        const params = new URLSearchParams(window.location.search);
        params.delete("q");
        params.delete("tags");
        params.delete("rtags");
        params.delete("variant");
        setSearchParams(params);
    }, [setSearchParams]);

    // Skill is the primary group; everything else is a secondary tag. The
    // secondary "Tags" rail excludes the per-task skill so it doesn't echo
    // chips already shown in the Skills row above.
    const allSkills = useMemo(() => {
        const counts = new Map<string, number>();
        for (const t of tasks) {
            if (t.skill) counts.set(t.skill, (counts.get(t.skill) ?? 0) + 1);
        }
        return [...counts.entries()].sort(
            ([a, ac], [b, bc]) => bc - ac || a.localeCompare(b),
        );
    }, [tasks]);

    const allTags = useMemo(() => {
        const counts = new Map<string, number>();
        for (const t of tasks) {
            for (const tag of t.tags) {
                if (tag === t.skill) continue;
                counts.set(tag, (counts.get(tag) ?? 0) + 1);
            }
        }
        // Sort by count desc, then alphabetical for stability.
        return [...counts.entries()].sort(
            ([a, ac], [b, bc]) => bc - ac || a.localeCompare(b),
        );
    }, [tasks]);

    const qLower = q.trim().toLowerCase();

    const filtered = useMemo(() => {
        let arr = tasks;
        if (selectedVariant != null) {
            arr = arr.filter(
                (t) => (t.variantId ?? DEFAULT_VARIANT_ID) === selectedVariant,
            );
        }
        if (selectedTags.length > 0) {
            // Match on either real tags or the derived skill, so the same
            // `tags` URL param works for both rails. Robust to new runs where
            // the skill comes from task_path but is missing from task.tags.
            arr = arr.filter((t) =>
                selectedTags.every((tag) => taskCarriesRepoTag(t, tag)),
            );
        }
        if (selectedReviewTags.length > 0) {
            arr = arr.filter((t) => {
                const rtags = reviewsByTask?.get(t.taskId)?.tags ?? [];
                return selectedReviewTags.every((tag) => rtags.includes(tag));
            });
        }
        if (qLower) {
            arr = arr.filter((t) => {
                if (t.taskId.toLowerCase().includes(qLower)) return true;
                if (
                    humanizeTaskId(t.taskId).toLowerCase().includes(qLower)
                )
                    return true;
                if (t.skill && t.skill.toLowerCase().includes(qLower))
                    return true;
                if (t.tags.some((tag) => tag.toLowerCase().includes(qLower)))
                    return true;
                const rtags = reviewsByTask?.get(t.taskId)?.tags ?? [];
                if (rtags.some((tag) => tag.toLowerCase().includes(qLower)))
                    return true;
                return false;
            });
        }
        return arr;
    }, [
        tasks,
        selectedVariant,
        selectedTags,
        selectedReviewTags,
        reviewsByTask,
        qLower,
    ]);

    const isFiltered =
        selectedVariant != null ||
        selectedTags.length > 0 ||
        selectedReviewTags.length > 0 ||
        qLower.length > 0;

    // Filter-aware metrics computed from `filtered`. These count every execution
    // (each replicate is a sample), so cost/duration totals reflect all compute
    // the run actually did — distinct from the grid below, which collapses
    // replicates to one row per task. The count label spells out both numbers.
    const metrics = useMemo(() => computeRunMetrics(filtered), [filtered]);
    // Empty on every ordinary run (fewer than two arms), which is what keeps the
    // comparison strip out of the way until a run actually has something to
    // compare.
    const variantMetrics = useMemo(
        () => computeVariantMetrics(filtered),
        [filtered],
    );
    // Some task has more than one graded replicate iff the per-task and
    // per-replicate graded counts differ. When true, the Pass-rate and Failed tiles switch to per-task units
    // (with the per-replicate figures shown as a sub-line) so they never mix.
    const hasRepeats = metrics.taskTotal !== metrics.graded;
    const hasVariants = variantMetrics.length > 0;
    const variantRates = variantMetrics
        .map((r) => r.metrics.taskPct)
        .filter((pct) => pct != null);

    // The grid collapses replicates to one row per (task, arm), so the count
    // beside the "Tasks" header must count the same thing to match it; when a run
    // has replicates we also surface the execution count.
    //
    // Keying on the arm as well as the task is what keeps this honest on a
    // multi-variant run: those rows are NOT collapsed in the grid, so counting
    // distinct task ids would print "6 tasks" above twelve visible rows and then
    // mislabel the other six as replicate executions.
    const taskCount = useMemo(
        () => new Set(tasks.map(taskVariantKey)).size,
        [tasks],
    );
    const filteredTaskCount = useMemo(
        () => new Set(filtered.map(taskVariantKey)).size,
        [filtered],
    );
    const hasReplicates = taskCount !== tasks.length;

    // Top-N visible tags + sticky-selected tags not in top-N.
    const visibleTags = useMemo(() => {
        if (showAllTags) return allTags;
        const top = allTags.slice(0, TOP_N_TAGS);
        const topNames = new Set(top.map(([t]) => t));
        const sticky = allTags.filter(
            ([t]) => selectedSet.has(t) && !topNames.has(t),
        );
        return [...top, ...sticky];
    }, [allTags, showAllTags, selectedSet]);
    const hiddenCount = allTags.length - visibleTags.length;

    // Skills cap is generous (20) since the universe is finite and rarely
    // exceeds that; selection stickiness still applies in case it ever does.
    const visibleSkills = useMemo(() => {
        const top = allSkills.slice(0, TOP_N_SKILLS);
        const topNames = new Set(top.map(([t]) => t));
        const sticky = allSkills.filter(
            ([t]) => selectedSet.has(t) && !topNames.has(t),
        );
        return [...top, ...sticky];
    }, [allSkills, selectedSet]);

    const emptyHint = (() => {
        const allFilterTags = [...selectedTags, ...selectedReviewTags];
        if (allFilterTags.length > 0 && !qLower) {
            return `no tasks match all selected tags (${allFilterTags.join(" + ")})`;
        }
        if (qLower && allFilterTags.length === 0) {
            return `no tasks match "${q.trim()}"`;
        }
        if (isFiltered) return "no tasks match the current filter";
        return "no tasks in this run";
    })();

    return (
        <div className="space-y-5">
            <div
                className={`grid grid-cols-2 ${
                    activation ? "md:grid-cols-6" : "md:grid-cols-5"
                } gap-3`}
            >
                <div className="col-span-2 bg-white border border-gray-200 rounded-lg p-4">
                    <div className="text-xs text-gray-500 uppercase tracking-wide">
                        Pass rate
                        {isFiltered && (
                            <span className="ml-2 text-studio-blue normal-case tracking-normal">
                                · filtered
                            </span>
                        )}
                        {hasVariants && (
                            <span className="ml-2 text-gray-400 normal-case tracking-normal">
                                {variantMetrics.length} arms
                                {/* An arm with no rate has no gap to the others. */}
                                {variantRates.length === variantMetrics.length &&
                                    ` · spread ${(
                                        Math.max(...variantRates) -
                                        Math.min(...variantRates)
                                    ).toFixed(0)} pts`}
                            </span>
                        )}
                    </div>
                    {hasVariants ? (
                        <PassRateByVariant rows={variantMetrics} />
                    ) : (() => {
                        // With repeats, the headline is the per-TASK rate — a
                        // task counts as passed if any replicate passed — and the
                        // raw per-replicate rate moves to a sub-line. Single-shot
                        // runs (taskTotal === graded) show the plain rate.
                        // null when nothing was MEASURED, so an empty or
                        // ungraded run reads neutral rather than as a 0%.
                        const pct = hasRepeats ? metrics.taskPct : metrics.pct;
                        const passed = hasRepeats
                            ? metrics.taskPassed
                            : metrics.passed;
                        // metrics.graded, NOT metrics.total: `pct` divides by
                        // the graded count, so labelling it with every row that
                        // ran renders a mismatched pair (and a red 0% next to
                        // "0 / 12" for a clean `coder-eval execute` run).
                        const totalN = hasRepeats
                            ? metrics.taskTotal
                            : metrics.graded;
                        return (
                            <>
                                <div className="flex items-baseline gap-2 mt-1">
                                    <span
                                        className={`text-2xl font-semibold tabular-nums ${passClass(pct)}`}
                                    >
                                        {fmtRate(pct)}
                                    </span>
                                    <span className="text-sm text-gray-500 tabular-nums">
                                        {passed} / {totalN}
                                        {hasRepeats && " tasks"}
                                    </span>
                                </div>
                                {hasRepeats && (
                                    <div
                                        className="text-xs text-gray-500 tabular-nums mt-0.5"
                                        title="A task counts as passed if any of its replicates passed. This is the underlying per-replicate rate across all runs."
                                    >
                                        {metrics.passed} / {metrics.graded}{" "}
                                        replicate runs
                                    </div>
                                )}
                                {/* The meter was unconditionally green, so a 77%
                                    run still read as healthy at a glance. It now
                                    carries the same traffic-light cutoffs as the
                                    number beside it. */}
                                <div className="mt-3 h-2 bg-gray-100 rounded-full overflow-hidden">
                                    <div
                                        className={`h-full ${passBarClass(pct)}`}
                                        style={{ width: `${pct ?? 0}%` }}
                                    />
                                </div>
                            </>
                        );
                    })()}
                </div>
                <Metric
                    label="Failed"
                    value={String(
                        hasRepeats ? metrics.taskFailed : metrics.failedTotal,
                    )}
                    sub={
                        // On repeated runs show the per-task count (tasks with no
                        // passing replicate) to match the per-task Pass rate, with
                        // the per-replicate breakdown as the sub-line.
                        hasRepeats
                            ? `${metrics.failedTotal} of ${metrics.graded} replicate runs`
                            : metrics.errored
                              ? `${metrics.failed} fail · ${metrics.errored} error`
                              : undefined
                    }
                    valueClass={
                        (hasRepeats ? metrics.taskFailed : metrics.failedTotal) >
                        0
                            ? "text-red-700"
                            : "text-gray-900"
                    }
                />
                {activation && (
                    <ActivationCard
                        runId={runId}
                        activation={activation}
                        sourceId={sourceId}
                    />
                )}
                <Metric
                    label="Total cost"
                    value={
                        metrics.cost != null
                            ? `$${metrics.cost.toFixed(2)}`
                            : "—"
                    }
                    sub={
                        // p50/p90 across pooled arms would describe a population
                        // that does not exist.
                        hasVariants
                            ? variantSub(variantMetrics, (m) =>
                                  m.cost != null
                                      ? `$${m.cost.toFixed(2)}`
                                      : null,
                              )
                            : metrics.costP50 != null && metrics.costP90 != null
                              ? `p50 $${metrics.costP50.toFixed(2)} · p90 $${metrics.costP90.toFixed(2)}`
                              : undefined
                    }
                />
                <Metric
                    label="Agent time"
                    value={fmtDuration(metrics.agentSeconds)}
                    sub={
                        hasVariants
                            ? variantSub(variantMetrics, (m) =>
                                  m.agentSeconds != null
                                      ? fmtDuration(m.agentSeconds)
                                      : null,
                              )
                            : metrics.agentSecondsP50 != null &&
                                metrics.agentSecondsP90 != null
                              ? `p50 ${fmtDuration(metrics.agentSecondsP50)} · p90 ${fmtDuration(metrics.agentSecondsP90)}`
                              : undefined
                    }
                />
            </div>

            {allVariants.length > 1 && (
                <VariantFilter
                    variants={allVariants}
                    selected={selectedVariant}
                    onSelect={selectVariant}
                />
            )}

            {/* The colored skill/review/tag filter rail (+ its color legend)
                is an internal-only surface — see lib/edition.ts. The public OSS
                edition hides it; per-task chips on the grid below still render
                (and stay clickable as filters). */}
            {isInternal &&
                (allSkills.length > 0 ||
                allTags.length > 0 ||
                (reviewTagCounts && reviewTagCounts.length > 0)) && (
                <div className="space-y-1.5">
                    <ChipLegend />
                    <CollapsibleRail id="run-tagrail">
                    <div className="flex flex-wrap items-center gap-1.5">
                        {visibleSkills.map(([tag, count]) => (
                            <ChipButton
                                key={`s:${tag}`}
                                tag={tag}
                                count={count}
                                variant="skill"
                                size="md"
                                active={selectedSet.has(tag)}
                                onClick={() => toggleTag(tag)}
                            />
                        ))}
                        {(reviewTagCounts ?? []).map(({ tag, count }) => (
                            <ChipButton
                                key={`r:${tag}`}
                                tag={tag}
                                count={count}
                                variant="review"
                                size="md"
                                active={selectedReviewSet.has(tag)}
                                onClick={() => toggleReviewTag(tag)}
                            />
                        ))}
                        {visibleTags.map(([tag, count]) => (
                            <ChipButton
                                key={`t:${tag}`}
                                tag={tag}
                                count={count}
                                variant="tag"
                                size="md"
                                active={selectedSet.has(tag)}
                                onClick={() => toggleTag(tag)}
                            />
                        ))}
                        {!showAllTags && hiddenCount > 0 && (
                            <button
                                type="button"
                                onClick={() => setShowAllTags(true)}
                                className="text-xs px-2 py-0.5 rounded border border-dashed border-gray-300 text-gray-500 hover:bg-gray-50 hover:text-gray-700 transition-colors"
                            >
                                +{hiddenCount} more
                            </button>
                        )}
                        {showAllTags && allTags.length > TOP_N_TAGS && (
                            <button
                                type="button"
                                onClick={() => setShowAllTags(false)}
                                className="text-xs px-2 py-0.5 rounded border border-dashed border-gray-300 text-gray-500 hover:bg-gray-50 hover:text-gray-700 transition-colors"
                            >
                                show less
                            </button>
                        )}
                    </div>
                    </CollapsibleRail>
                </div>
            )}

            <div className="flex items-baseline gap-3 pt-1">
                <h2 className="text-sm font-semibold text-gray-900">Tasks</h2>
                <span className="text-xs text-gray-500 tabular-nums">
                    {isFiltered
                        ? `${filteredTaskCount} / ${taskCount}${hasReplicates ? " tasks" : ""}`
                        : hasReplicates
                          ? `${taskCount} tasks · ${tasks.length} runs · click to open`
                          : `${tasks.length} total · click to open`}
                </span>
                {isFiltered && (
                    <button
                        type="button"
                        onClick={clearAll}
                        className="text-xs text-gray-500 hover:text-gray-900 underline"
                    >
                        clear filter
                    </button>
                )}
            </div>

            <TaskGrid
                runId={runId}
                tasks={filtered}
                selectedSet={selectedSet}
                onToggleTag={toggleTag}
                emptyHint={emptyHint}
                reviewsByTask={reviewsByTask}
                reviewSelectedSet={selectedReviewSet}
                onToggleReviewTag={toggleReviewTag}
                matureSourceRuns={matureSourceRuns}
                sourceId={sourceId}
            />
        </div>
    );
}
