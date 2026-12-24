"use client";

import { fmtUsd, fmtUsdTick } from "@/lib/format";
import type { RunPoint } from "@/lib/overview";
import { HarnessLineChart, type HarnessChartProps } from "./harness-line-chart";

export function costFloorNote(point: RunPoint): string | null {
    const n = point.costIncompleteTasks;
    if (!n) return null;
    return `lower bound · ${n} ${n === 1 ? "task lacks" : "tasks lack"} a complete cost`;
}

export function CostPerPassedTaskChart(props: HarnessChartProps) {
    return (
        <HarnessLineChart
            {...props}
            metric="costPerPassedTask"
            suffix="per passed task"
            emptyText="no passing tasks with a recorded cost"
            format={fmtUsd}
            tickFormat={fmtUsdTick}
            secondary={costFloorNote}
        />
    );
}
