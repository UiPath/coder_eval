import { promises as fs } from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

vi.mock("next/cache", () => ({
    unstable_cache: <T extends (...a: never[]) => unknown>(fn: T) => fn,
}));

let localDir: string;

beforeEach(async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-11-10T09:00:00Z"));
    localDir = await fs.mkdtemp(path.join(os.tmpdir(), "overview-cost-"));
    vi.stubEnv("EVALBOARD_LOCAL_RUNS_DIR", localDir);
    vi.stubEnv("EVALBOARD_RUNS_DIR", "");
    vi.resetModules();
    const run = path.join(localDir, "2026-11-09_03-00-00");
    await fs.mkdir(run);
    await fs.writeFile(
        path.join(run, "run.json"),
        JSON.stringify({
            task_results: [
                {
                    task_id: "a",
                    status: "SUCCESS",
                    tags: ["keep"],
                    total_cost_usd: 5,
                    agent_cost_usd: 2,
                    cost_complete: true,
                },
                {
                    task_id: "b",
                    status: "TIMEOUT",
                    tags: ["keep"],
                    total_cost_usd: 4,
                    agent_cost_usd: 4,
                    cost_complete: false,
                },
                {
                    task_id: "c",
                    status: "SUCCESS",
                    tags: ["other"],
                    total_cost_usd: 12,
                    agent_cost_usd: 10,
                    cost_complete: true,
                },
            ],
        }),
    );
});

afterEach(async () => {
    vi.useRealTimers();
    vi.unstubAllEnvs();
    await fs.rm(localDir, { recursive: true, force: true });
});

test("getOverview plots agent cost for the tasks the filter keeps", async () => {
    const { getOverview } = await import("@/lib/overview");
    const all = await getOverview("30d");
    expect(all.runs).toMatchObject([
        { costPerPassedTask: 8, costIncompleteTasks: 1 },
    ]);
    const scoped = await getOverview("30d", "keep");
    expect(scoped.runs).toMatchObject([
        { costPerPassedTask: 6, costIncompleteTasks: 1 },
    ]);
});
