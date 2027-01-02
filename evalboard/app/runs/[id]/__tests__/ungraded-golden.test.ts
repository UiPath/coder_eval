import { describe, expect, test } from "vitest";
import {
    toTaskRows,
    type RawTaskResult,
    type TaskResultSummary,
} from "@/lib/runs";
import { perTaskGradedCounts, perTaskPassCounts } from "@/lib/status";
import { taskVariantKey } from "@/lib/variants";
import { computeRunMetrics, computeVariantMetrics } from "../run-view";

// One invariant, asserted through every rate surface a `coder-eval execute` run
// touches: an UNGRADED row leaves BOTH sides of the rate.
//
// This is arithmetic over a data shape, not a code pattern, so no lint rule
// catches it — and the first ungraded sweep proved a correct guard can still be
// applied to the wrong denominator: `pct` divided by the graded count while the
// LABEL beside it read `passed / total`, so 8 graded passes next to 2 ungraded
// rows rendered "80%" beside "8 / 12", and a plain 12-task execute run rendered
// a red "0%  0 / 12".

function row(
    taskId: string,
    extra: Partial<TaskResultSummary> = {},
): TaskResultSummary {
    return {
        taskId,
        variantId: null,
        replicateIndex: null,
        status: "SUCCESS",
        weightedScore: 1.0,
        durationSeconds: 1.0,
        totalCostUsd: 0.1,
        actualCommands: null,
        totalTurns: null,
        expectedTurns: null,
        expectedSeconds: null,
        hasFinalReply: false,
        inputTokens: null,
        outputTokens: null,
        cacheCreationTokens: null,
        cacheReadTokens: null,
        model: null,
        tags: [],
        skill: null,
        matureSkipped: false,
        ...extra,
    };
}

const ungraded = (taskId: string, extra: Partial<TaskResultSummary> = {}) =>
    row(taskId, { status: "NOT_GRADED", weightedScore: null, ...extra });

describe("a fully ungraded run reports 0 of 0, never 0%", () => {
    const tasks = Array.from({ length: 12 }, (_, i) => ungraded(`t${i}`));
    const m = computeRunMetrics(tasks);

    test("every row is bucketed as ungraded, none as failed", () => {
        expect(m.total).toBe(12);
        expect(m.ungraded).toBe(12);
        expect(m.failed).toBe(0);
        expect(m.errored).toBe(0);
        expect(m.passed).toBe(0);
    });

    test("the denominator the tile renders is zero, so the tile reads neutral", () => {
        // `graded`, not `total`. The rates are null when this is 0, which is what
        // stops a clean execute run rendering as a red measured 0%.
        expect(m.graded).toBe(0);
        expect(m.pct).toBeNull();
        expect(m.taskPct).toBeNull();
    });

    test("the per-task rollup does not score them as failures", () => {
        // 0 of 0 tasks, not 0 of 12: an all-ungraded task is absent from the
        // rollup entirely rather than appearing as a task that failed.
        expect(m.taskTotal).toBe(0);
        expect(m.taskPassed).toBe(0);
        expect(m.taskFailed).toBe(0);
    });
});

describe("a mixed run divides by the graded rows on both halves of the tile", () => {
    const tasks = [
        ...Array.from({ length: 8 }, (_, i) => row(`p${i}`)),
        row("f0", { status: "FAILURE", weightedScore: 0 }),
        row("f1", { status: "FAILURE", weightedScore: 0 }),
        ungraded("u0"),
        ungraded("u1"),
    ];
    const m = computeRunMetrics(tasks);

    test("pct and its label describe the same sample", () => {
        expect(m.total).toBe(12);
        expect(m.graded).toBe(10);
        expect(m.passed).toBe(8);
        expect(m.pct).toBeCloseTo(80);
        // The pair the tile renders: "80%  8 / 10". Dividing by `total` here is
        // the bug this asserts against — it produced "80%  8 / 12".
        expect(m.passed / m.graded).toBeCloseTo(m.pct! / 100);
    });

    test("ungraded rows are not counted as failures", () => {
        expect(m.failed).toBe(2);
        expect(m.failedTotal).toBe(2);
    });
});

describe("repeats: an ungraded replicate leaves both sides of the k/N badge", () => {
    const tasks = [
        row("t", { replicateIndex: 0 }),
        ungraded("t", { replicateIndex: 1 }),
        ungraded("u", { replicateIndex: 0 }),
        ungraded("u", { replicateIndex: 1 }),
    ];

    test("the badge reads 1/1, not 1/2", () => {
        const passes = perTaskPassCounts(tasks);
        const graded = perTaskGradedCounts(tasks);
        const key = taskVariantKey({ taskId: "t", variantId: null });
        expect(passes.get(key)).toBe(1);
        expect(graded.get(key)).toBe(1);
    });

    test("a task whose every replicate was ungraded is absent, not 0/2", () => {
        const graded = perTaskGradedCounts(tasks);
        expect(graded.has(taskVariantKey({ taskId: "u", variantId: null }))).toBe(
            false,
        );
    });
});

describe("variants: each arm's rate excludes its own ungraded rows", () => {
    const tasks = [
        row("t0", { variantId: "a" }),
        ungraded("t1", { variantId: "a" }),
        row("t0", { variantId: "b", status: "FAILURE", weightedScore: 0 }),
        ungraded("t1", { variantId: "b" }),
    ];
    const rows = computeVariantMetrics(tasks);

    test("arm a is 100% of one graded task, not 50% of two", () => {
        const a = rows.find((r) => r.variantId === "a")!.metrics;
        expect(a.graded).toBe(1);
        expect(a.taskTotal).toBe(1);
        expect(a.taskPassed).toBe(1);
    });

    test("arm b is a measured 0% — an ungraded row must not soften a real failure", () => {
        const b = rows.find((r) => r.variantId === "b")!.metrics;
        expect(b.graded).toBe(1);
        expect(b.taskTotal).toBe(1);
        expect(b.taskPassed).toBe(0);
    });
});

// The second half of the invariant: a crash that nobody graded is not evidence.
// Its ERROR status and the 0.0 that the bridge writes look like a graded miss, and
// only `has_grade` tells them apart.
describe("a crash that nobody graded does not measure its variant", () => {
    const raw = (
        task_id: string,
        status: string,
        extra: Partial<RawTaskResult> = {},
    ): RawTaskResult => ({
        task_id,
        variant_id: "default",
        replicate_index: 0,
        status,
        weighted_score: status === "NOT_GRADED" ? null : 0,
        has_grade: false,
        ...extra,
    });
    const metrics = (...rows: RawTaskResult[]) =>
        computeRunMetrics(toTaskRows(rows));

    test("beside an ungraded row there is no rate, and the counts stay", () => {
        const m = metrics(raw("crash", "ERROR"), raw("ran", "NOT_GRADED"));
        expect(m.pct).toBeNull();
        expect(m.taskPct).toBeNull();
        expect([m.passed, m.graded, m.errored]).toEqual([0, 1, 1]);
    });

    test("the same crash with a grade is a measured 0%", () => {
        const m = metrics(
            raw("crash", "ERROR", { has_grade: true }),
            raw("ran", "NOT_GRADED"),
        );
        expect(m.pct).toBe(0);
        expect(m.taskPct).toBe(0);
    });

    test("beside a graded pass it still counts as a failure", () => {
        const m = metrics(
            raw("crash", "ERROR"),
            raw("ran", "NOT_GRADED"),
            raw("pass", "SUCCESS", { weighted_score: 1, has_grade: true }),
        );
        expect(m.pct).toBe(50);
    });

    test("with no ungraded row the 0% stands, as in the roll-ups", () => {
        expect(metrics(raw("a", "ERROR"), raw("b", "TIMEOUT")).pct).toBe(0);
    });

    test("a filter that hides the ungraded row does not bring the 0% back", () => {
        const rows = toTaskRows([raw("crash", "ERROR"), raw("ran", "NOT_GRADED")]);
        const m = computeRunMetrics(rows.filter((r) => r.taskId === "crash"));
        expect(m.graded).toBe(1);
        expect(m.pct).toBeNull();
    });

    test("only the arm that nothing measured loses its rate", () => {
        const rows = computeVariantMetrics(
            toTaskRows([
                raw("crash", "ERROR", { variant_id: "blind" }),
                raw("ran", "NOT_GRADED", { variant_id: "blind" }),
                raw("crash", "ERROR", { variant_id: "graded", has_grade: true }),
                raw("ran", "SUCCESS", {
                    variant_id: "graded",
                    weighted_score: 1,
                    has_grade: true,
                }),
            ]),
        );
        expect(rows.map((r) => [r.variantId, r.metrics.taskPct])).toEqual([
            ["blind", null],
            ["graded", 50],
        ]);
    });

    test("no k/N badge on its replicates", () => {
        const rows = toTaskRows([
            raw("crash", "ERROR"),
            raw("crash", "ERROR", { replicate_index: 1 }),
            raw("ran", "NOT_GRADED"),
        ]);
        expect(perTaskGradedCounts(rows).size).toBe(0);
    });
});
