import { promises as fs } from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

vi.mock("next/cache", () => ({
    unstable_cache: <T extends (...a: never[]) => unknown>(fn: T) => fn,
}));

let localDir: string;

async function addRun(id: string, ...rows: Record<string, unknown>[]) {
    await fs.mkdir(path.join(localDir, id));
    await fs.writeFile(
        path.join(localDir, id, "run.json"),
        JSON.stringify({
            task_results: rows.map((r, i) => ({
                task_id: `t${i}`,
                expected_turns: 10,
                visible_turns: 5,
                ...r,
            })),
        }),
    );
}

beforeEach(async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-11-10T09:00:00Z"));
    localDir = await fs.mkdtemp(path.join(os.tmpdir(), "overview-unmeasured-"));
    vi.stubEnv("EVALBOARD_LOCAL_RUNS_DIR", localDir);
    vi.stubEnv("EVALBOARD_RUNS_DIR", "");
    vi.resetModules();
});

afterEach(async () => {
    vi.useRealTimers();
    vi.unstubAllEnvs();
    await fs.rm(localDir, { recursive: true, force: true });
});

test("a run that nothing measured has no point in the charts and leaves the average", async () => {
    const crash = { status: "ERROR", weighted_score: 0 };
    await addRun(
        "2026-11-08_03-00-00",
        { ...crash, has_grade: false },
        { status: "NOT_GRADED", weighted_score: null, has_grade: false },
    );
    await addRun(
        "2026-11-09_03-00-00",
        { ...crash, has_grade: true },
        { status: "SUCCESS", weighted_score: 1, has_grade: true },
    );

    const { avgRunSuccessRate, getOverview } = await import("@/lib/overview");
    const { runs } = await getOverview("30d");

    expect(runs).toMatchObject([
        { runId: "2026-11-08_03-00-00", successRate: null, turnBudgetRate: null },
        { runId: "2026-11-09_03-00-00", successRate: 50, turnBudgetRate: 50 },
    ]);
    expect(avgRunSuccessRate(runs)).toBe(50);
});
