"use client";

import { HarnessLineChart, type HarnessChartProps } from "./harness-line-chart";

export function DailySuccessChart(props: HarnessChartProps) {
    return (
        <HarnessLineChart
            {...props}
            metric="successRate"
            suffix="success"
            emptyText="no tasks"
        />
    );
}
