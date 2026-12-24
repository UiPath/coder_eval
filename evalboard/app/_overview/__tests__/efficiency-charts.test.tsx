import { describe, expect, test } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import type { RunPoint } from "@/lib/overview";
import { costFloorNote } from "../cost-chart";
import { EfficiencyCharts } from "../efficiency-charts";

function point(overrides: Partial<RunPoint> = {}): RunPoint {
    return {
        runId: "2026-08-18_04-51-58",
        timestamp: Date.UTC(2026, 7, 18),
        harness: "codex",
        successRate: 96,
        turnBudgetRate: 87,
        withinExpectedTimeRate: 78,
        timePerPassedTask: 192,
        costPerPassedTask: 1.25,
        costIncompleteTasks: 0,
        ...overrides,
    };
}

function renderCharts(scoped = false) {
    return render(
        <EfficiencyCharts
            data={[point()]}
            harnesses={["codex"]}
            windowStart={Date.UTC(2026, 7, 1)}
            windowEnd={Date.UTC(2026, 7, 31)}
            scoped={scoped}
        />,
    );
}

function expectActiveTab(
    container: HTMLElement,
    name: string,
    metric: string,
) {
    expect(screen.getByRole("tab", { selected: true })).toHaveTextContent(name);
    const charts = [...container.querySelectorAll("[data-metric]")];
    expect(charts.map((c) => c.getAttribute("data-metric"))).toEqual([metric]);
}

describe("EfficiencyCharts", () => {
    test("opens on the wall-clock metric", () => {
        renderCharts();
        expect(screen.getByRole("heading")).toHaveTextContent(
            "Agent Time per Passed Task",
        );
        expect(
            screen.getByRole("tab", { name: "Time" }),
        ).toHaveAttribute("aria-selected", "true");
    });

    test("the Turns tab still reaches the retired turn-budget chart", () => {
        // The turn budget is kept visible while the derived expected-time line
        // is being watched; retiring it is deleting this tab.
        renderCharts();
        fireEvent.click(screen.getByRole("tab", { name: "Turns" }));
        expect(screen.getByRole("heading")).toHaveTextContent(
            "Within Expected Turns (%)",
        );
        expect(screen.getByText(/1.5× their expected turns/)).toBeInTheDocument();
        expect(
            screen.getByRole("tab", { name: "Turns" }),
        ).toHaveAttribute("aria-selected", "true");
        expect(screen.getByRole("tab", { name: "Time" })).toHaveAttribute(
            "aria-selected",
            "false",
        );
    });

    test("the Cost tab shows cost per passed task", () => {
        const { container } = renderCharts();
        fireEvent.click(screen.getByRole("tab", { name: "Cost" }));
        expect(screen.getByRole("heading")).toHaveTextContent(
            "Cost per Passed Task",
        );
        expect(
            screen.getByText(/Agent USD of every task that ran/),
        ).toBeInTheDocument();
        expectActiveTab(container, "Cost", "costPerPassedTask");
    });

    test("switching back restores the wall-clock blurb", () => {
        const { container } = renderCharts();
        fireEvent.click(screen.getByRole("tab", { name: "Turns" }));
        fireEvent.click(screen.getByRole("tab", { name: "Time" }));
        expect(
            screen.getByText(/Agent seconds of every task that ran/),
        ).toBeInTheDocument();
        expectActiveTab(container, "Time", "timePerPassedTask");
    });

    test("says so when the numbers are filter-scoped", () => {
        renderCharts(true);
        expect(
            screen.getByText(/scoped to the active filter/),
        ).toBeInTheDocument();
    });

    test("no filter note when the window is unscoped", () => {
        renderCharts();
        expect(screen.queryByText(/scoped to the active filter/)).toBeNull();
    });
});

describe("costFloorNote", () => {
    test("marks a run whose cost is a lower bound", () => {
        expect(costFloorNote(point({ costIncompleteTasks: 1 }))).toBe(
            "lower bound · 1 task lacks a complete cost",
        );
        expect(costFloorNote(point({ costIncompleteTasks: 3 }))).toBe(
            "lower bound · 3 tasks lack a complete cost",
        );
    });

    test("says nothing when every task has a complete cost", () => {
        expect(costFloorNote(point())).toBeNull();
    });
});
