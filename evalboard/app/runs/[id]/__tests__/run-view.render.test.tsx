import { afterEach, describe, expect, test, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import type { TaskResultSummary } from "@/lib/runs";

// RunView reads the URL via next/navigation hooks; stub them so it renders in
// jsdom. The filter state we don't exercise here just resolves to "no filter".
const nav = vi.hoisted(() => ({ search: new URLSearchParams() }));
vi.mock("next/navigation", () => ({
    useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
    usePathname: () => "/runs/r1",
    useSearchParams: () => nav.search,
}));

afterEach(() => {
    nav.search = new URLSearchParams();
});

const { RunView } = await import("../run-view");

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
        unmeasured: false,
        durationSeconds: 1.0,
        agentSeconds: 1.0,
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

describe("RunView — Pass-rate / Failed tiles for repeated runs", () => {
    test("headline is per-task with a per-replicate sub-line; Failed matches", () => {
        // task A: 1/2 replicates pass → task passes. task B: 0/2 → task fails.
        // Per-task: 1/2 passed, 1 failed. Per-replicate: 1/4 passed, 3 failed.
        render(
            <RunView sourceId="skills"
                runId="r1"
                tasks={[
                    row("A", { replicateIndex: 0, status: "SUCCESS" }),
                    row("A", { replicateIndex: 1, status: "FAILURE" }),
                    row("B", { replicateIndex: 0, status: "FAILURE" }),
                    row("B", { replicateIndex: 1, status: "FAILURE" }),
                ]}
            />,
        );

        // Headline: per-task rate + "/ N tasks", with per-replicate as sub-line.
        expect(screen.getByText(/1\s*\/\s*2\s*tasks/)).toBeInTheDocument();
        expect(
            screen.getByText(/1\s*\/\s*4\s*replicate runs/),
        ).toBeInTheDocument();
        // Failed tile is per-task (1), with the per-replicate breakdown as sub.
        expect(
            screen.getByText(/3\s*of\s*4\s*replicate runs/),
        ).toBeInTheDocument();
    });

    test("single-shot run keeps the plain per-replicate rate (no 'tasks' suffix)", () => {
        render(
            <RunView sourceId="skills"
                runId="r1"
                tasks={[
                    row("A", { status: "SUCCESS" }),
                    row("B", { status: "FAILURE" }),
                ]}
            />,
        );
        // No repeats → headline shows "1 / 2" without the " tasks" suffix and no
        // "replicate runs" sub-line.
        expect(screen.getByText(/1\s*\/\s*2$/)).toBeInTheDocument();
        expect(screen.queryByText(/replicate runs/)).toBeNull();
    });
});

describe("RunView — multi-variant runs replace the pooled pass rate", () => {
    // Arm A passes everything, arm B fails everything. The pooled rate would be
    // 50%, which describes neither configuration; the whole point of the tile
    // change is that this number no longer appears anywhere on the page.
    const AB = [
        row("X", { variantId: "A", status: "SUCCESS", totalCostUsd: 0.1, agentSeconds: 1 }),
        row("Y", { variantId: "A", status: "SUCCESS", totalCostUsd: 0.1, agentSeconds: 1 }),
        row("X", { variantId: "B", status: "FAILURE", totalCostUsd: 0.3, agentSeconds: 5 }),
        row("Y", { variantId: "B", status: "FAILURE", totalCostUsd: 0.3, agentSeconds: 5 }),
    ];

    test("each arm gets its own rate and the blended rate is gone", () => {
        render(<RunView sourceId="skills" runId="r1" tasks={AB} />);

        expect(screen.getByText("100%")).toBeInTheDocument();
        expect(screen.getByText("0%")).toBeInTheDocument();
        // The blended 50% must not be rendered at all.
        expect(screen.queryByText("50%")).toBeNull();
        expect(screen.getByText(/2 arms · spread 100 pts/)).toBeInTheDocument();
    });

    test("spend and elapsed time keep their pooled total, split by arm on the sub-line", () => {
        render(<RunView sourceId="skills" runId="r1" tasks={AB} />);

        // Pooled totals stay: a run's cost is real however many arms produced it.
        expect(screen.getByText("$0.80")).toBeInTheDocument();
        expect(screen.getByText("Agent time")).toBeInTheDocument();
        // Agent seconds (1+1+5+5), not the rows' full durations (4 x 1s).
        expect(screen.getByText("12s")).toBeInTheDocument();
        // ...with the per-arm split replacing p50/p90, which would describe a
        // pooled population that does not exist.
        expect(screen.getByText("A $0.20 · B $0.60")).toBeInTheDocument();
        expect(screen.getByText("A 2s · B 10s")).toBeInTheDocument();
        expect(screen.queryByText(/p50/)).toBeNull();
    });

    test("a single-arm run is untouched: pooled rate and p50/p90 as before", () => {
        render(
            <RunView
                sourceId="skills"
                runId="r1"
                tasks={[
                    row("X", { variantId: "only", status: "SUCCESS" }),
                    row("Y", { variantId: "only", status: "FAILURE" }),
                ]}
            />,
        );
        expect(screen.getByText("50%")).toBeInTheDocument();
        expect(screen.queryByText(/arms · spread/)).toBeNull();
        // Both the cost and time tiles carry one, hence getAll.
        expect(screen.getAllByText(/p50/).length).toBe(2);
    });
});

describe("RunView — a variant that nothing measured", () => {
    // As toTaskRows gives them: a crash that nobody graded, beside an ungraded row.
    const blind = (variantId: string | null = null) => [
        row("crash", {
            variantId,
            status: "ERROR",
            weightedScore: null,
            unmeasured: true,
        }),
        row("ran", {
            variantId,
            status: "NOT_GRADED",
            weightedScore: null,
            unmeasured: true,
        }),
    ];

    test("the tile shows a neutral dash, not a red 0%", () => {
        render(<RunView sourceId="skills" runId="r1" tasks={blind()} />);

        const tile = screen.getByText("Pass rate").parentElement!;
        expect(within(tile).getByText("—")).toHaveClass("text-gray-500");
        expect(within(tile).queryByText("0%")).toBeNull();
        // One replicate per task: an ungraded row is not a repeat.
        expect(within(tile).getByText("0 / 1")).toBeInTheDocument();
        expect(within(tile).queryByText(/replicate runs/)).toBeNull();
        // The crash is a fact, so the Failed tile keeps it.
        const failed = screen.getByText("Failed", { selector: "div" });
        expect(within(failed.parentElement!).getByText("1")).toBeInTheDocument();
    });

    test("with repeats, both sub-lines count the graded replicates", () => {
        const again = blind().map((r) => ({ ...r, replicateIndex: 1 }));
        render(
            <RunView
                sourceId="skills"
                runId="r1"
                tasks={[...blind(), ...again]}
            />,
        );

        const tile = screen.getByText("Pass rate").parentElement!;
        expect(within(tile).getByText("—")).toBeInTheDocument();
        expect(within(tile).getByText("0 / 1 tasks")).toBeInTheDocument();
        expect(within(tile).getByText("0 / 2 replicate runs")).toBeInTheDocument();
        expect(screen.getByText("2 of 2 replicate runs")).toBeInTheDocument();
    });

    test("a measured run keeps its repeats when one replicate of each task has no grade", () => {
        const ungraded = { status: "NOT_GRADED", weightedScore: null };
        render(
            <RunView
                sourceId="skills"
                runId="r1"
                tasks={[
                    row("a", { replicateIndex: 0 }),
                    row("a", { replicateIndex: 1, ...ungraded }),
                    row("b", { replicateIndex: 0, status: "FAILURE", weightedScore: 0 }),
                    row("b", { replicateIndex: 1, ...ungraded }),
                ]}
            />,
        );

        const tile = screen.getByText("Pass rate").parentElement!;
        expect(within(tile).getByText("50%")).toBeInTheDocument();
        expect(within(tile).getByText("1 / 2 tasks")).toBeInTheDocument();
        expect(within(tile).getByText("1 / 2 replicate runs")).toBeInTheDocument();
        expect(screen.getByText("1 of 2 replicate runs")).toBeInTheDocument();
    });

    test("its arm shows a dash, and there is no spread to the other arm", () => {
        render(
            <RunView
                sourceId="skills"
                runId="r1"
                tasks={[...blind("A"), row("ran", { variantId: "B" })]}
            />,
        );

        const tile = screen.getByText(/^Pass rate/).parentElement!;
        expect(within(tile).getByText("—")).toBeInTheDocument();
        expect(within(tile).getByText("100%")).toBeInTheDocument();
        expect(within(tile).getByText("2 arms")).toBeInTheDocument();
        expect(within(tile).queryByText(/spread/)).toBeNull();
    });
});

describe("RunView — variant filter", () => {
    const AB = [
        row("X", { variantId: "A", status: "SUCCESS" }),
        row("Y", { variantId: "A", status: "SUCCESS" }),
        row("X", { variantId: "B", status: "FAILURE" }),
        row("Y", { variantId: "B", status: "FAILURE" }),
    ];

    test("offered on a multi-arm run only", () => {
        const { unmount } = render(
            <RunView sourceId="skills" runId="r1" tasks={AB} />,
        );
        const group = screen.getByRole("group", { name: "Filter by variant" });
        expect(group).toHaveTextContent("allAB");
        expect(screen.getByRole("button", { name: "all" })).toHaveAttribute(
            "aria-pressed",
            "true",
        );
        unmount();

        render(
            <RunView
                sourceId="skills"
                runId="r1"
                tasks={[row("X", { variantId: "only" })]}
            />,
        );
        expect(screen.queryByRole("group", { name: "Filter by variant" })).toBeNull();
    });

    test("a selected arm scopes the tiles and the grid to its rows", () => {
        nav.search = new URLSearchParams("variant=B");
        render(<RunView sourceId="skills" runId="r1" tasks={AB} />);

        expect(screen.getByRole("button", { name: "B" })).toHaveAttribute(
            "aria-pressed",
            "true",
        );
        expect(screen.getByText("0%")).toBeInTheDocument();
        expect(screen.queryByText("100%")).toBeNull();
        expect(screen.queryByText(/arms · spread/)).toBeNull();
        expect(screen.getByText("2 / 4")).toBeInTheDocument();
    });

    test("an unknown arm in the URL is ignored", () => {
        nav.search = new URLSearchParams("variant=nope");
        render(<RunView sourceId="skills" runId="r1" tasks={AB} />);
        expect(screen.getByText(/2 arms · spread 100 pts/)).toBeInTheDocument();
    });

    test("picking an arm writes it to the URL", () => {
        const replace = vi.spyOn(window.history, "replaceState");
        render(<RunView sourceId="skills" runId="r1" tasks={AB} />);
        fireEvent.click(screen.getByRole("button", { name: "B" }));
        expect(replace).toHaveBeenLastCalledWith(null, "", "/runs/r1?variant=B");
        replace.mockRestore();
    });
});
