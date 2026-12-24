"use client";

import { HarnessLineChart, type HarnessChartProps } from "./harness-line-chart";

export function TurnBudgetChart(props: HarnessChartProps) {
    return (
        <HarnessLineChart
            {...props}
            metric="turnBudgetRate"
            suffix="within turn budget"
            emptyText="no tasks with a turn budget"
        />
    );
}
