"use client";

import {
    CartesianGrid,
    Line,
    LineChart,
    ResponsiveContainer,
    Tooltip,
    XAxis,
    YAxis,
} from "recharts";
import type { RunPoint } from "@/lib/overview";
import { fmtUsd } from "@/lib/format";
import { pivotByHarness } from "./harness-series";
import { HarnessLegend, HarnessTooltip } from "./harness-legend";

// MM-DD tick label on the axis; full date+time appears in the tooltip.
function shortLabel(ms: number): string {
    const d = new Date(ms);
    const m = String(d.getUTCMonth() + 1).padStart(2, "0");
    const day = String(d.getUTCDate()).padStart(2, "0");
    return `${m}-${day}`;
}

// Axis ticks want fewer digits than the tooltip: $0.50, $1.20, $12.
function axisUsd(v: number): string {
    if (v === 0) return "$0";
    if (v >= 10) return `$${v.toFixed(0)}`;
    return `$${v.toFixed(2)}`;
}

// Sibling of TimePerPassedTaskChart: same axes, styling and per-harness split,
// plotting USD per passed task instead of seconds. Driven by the same windowed
// RunPoint[] so the shared harness and tag selectors control it too. Per-harness
// lines matter as much here as for time: harnesses run different models at
// different rates, so one blended line would plot the schedule, not the price.
export function CostPerPassedTaskChart({
    data,
    harnesses,
    windowStart,
    windowEnd,
}: {
    data: RunPoint[];
    harnesses: string[];
    windowStart: number;
    windowEnd: number;
}) {
    const { rows, series } = pivotByHarness(
        data,
        harnesses,
        "costPerPassedTask",
    );
    return (
        <div className="space-y-1">
            <div className="w-full h-56 relative">
                <span className="absolute top-1 right-2 text-[10px] text-gray-400 tabular-nums">
                    UTC
                </span>
                <ResponsiveContainer width="100%" height="100%">
                    <LineChart
                        data={rows}
                        margin={{ top: 8, right: 16, left: 0, bottom: 0 }}
                    >
                        <CartesianGrid stroke="#f3f4f6" vertical={false} />
                        <XAxis
                            type="number"
                            dataKey="timestamp"
                            domain={[windowStart, windowEnd]}
                            tickFormatter={shortLabel}
                            tick={{ fontSize: 11, fill: "#6b7280" }}
                            tickLine={false}
                            axisLine={{ stroke: "#e5e7eb" }}
                            minTickGap={32}
                            scale="time"
                        />
                        <YAxis
                            // Zero-based: these are dollars, so the distance from
                            // the axis is the magnitude a reader compares.
                            domain={[0, "auto"]}
                            tickFormatter={axisUsd}
                            tick={{ fontSize: 11, fill: "#6b7280" }}
                            tickLine={false}
                            axisLine={false}
                            width={48}
                        />
                        <Tooltip
                            content={
                                <HarnessTooltip
                                    series={series}
                                    suffix="per passed task"
                                    emptyText="no passing tasks"
                                    format={fmtUsd}
                                />
                            }
                            cursor={{
                                stroke: "#e5e7eb",
                                strokeDasharray: "3 3",
                            }}
                        />
                        {series.map((s) => (
                            <Line
                                key={s.dataKey}
                                type="linear"
                                dataKey={s.dataKey}
                                stroke={s.color}
                                strokeWidth={2}
                                dot={{ r: 3, fill: s.color }}
                                activeDot={{ r: 4 }}
                                // Same gap rule as the time chart: a run with no
                                // pass (or no recorded cost) is absent from the
                                // pivot and reads as a bridged gap, not $0.
                                connectNulls={true}
                                isAnimationActive={false}
                            />
                        ))}
                    </LineChart>
                </ResponsiveContainer>
            </div>
            <HarnessLegend series={series} />
        </div>
    );
}
