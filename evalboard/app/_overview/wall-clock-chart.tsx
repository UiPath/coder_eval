"use client";

import { fmtTaskSeconds } from "@/lib/timing";
import { HarnessLineChart, type HarnessChartProps } from "./harness-line-chart";

// The within-expected rate belongs to one run, so it reads as a hover detail on
// that run's point rather than as a headline over a multi-run chart.
export function TimePerPassedTaskChart(props: HarnessChartProps) {
    return (
        <HarnessLineChart
            {...props}
            metric="timePerPassedTask"
            suffix="per passed task"
            emptyText="no passing tasks"
            format={fmtTaskSeconds}
            secondary={(p) =>
                p.withinExpectedTimeRate == null
                    ? null
                    : `${p.withinExpectedTimeRate.toFixed(0)}% within 2× expected`
            }
        />
    );
}
