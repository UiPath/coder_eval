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
import { fmtUtcDay } from "@/lib/format";
import type { RunPoint } from "@/lib/overview";
import { pivotByHarness, type HarnessMetric } from "./harness-series";
import { HarnessLegend, HarnessTooltip } from "./harness-legend";

export interface HarnessChartProps {
    data: RunPoint[];
    harnesses: string[];
    windowStart: number;
    windowEnd: number;
}

// One line per harness for one RunPoint metric. Every overview chart is this
// component plus its own metric, units and tooltip wording.
export function HarnessLineChart({
    data,
    harnesses,
    windowStart,
    windowEnd,
    metric,
    suffix,
    emptyText,
    format,
    tickFormat,
    secondary,
}: HarnessChartProps & {
    metric: HarnessMetric;
    suffix: string;
    emptyText: string;
    // Tooltip value formatter. Omitted, the metric is a percentage: the tooltip
    // prints "%" and the axis is fixed at 0–100.
    format?: (value: number) => string;
    // Axis formatter, when it differs from `format`.
    tickFormat?: (value: number) => string;
    // Optional second tooltip line for a run. Null omits it.
    secondary?: (point: RunPoint) => string | null;
}) {
    const { rows, series } = pivotByHarness(data, harnesses, metric);
    const pointAt = new Map(
        data.map((p) => [`${p.harness}|${p.timestamp}`, p]),
    );
    return (
        <div className="space-y-1" data-metric={metric}>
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
                            tickFormatter={fmtUtcDay}
                            tick={{ fontSize: 11, fill: "#6b7280" }}
                            tickLine={false}
                            axisLine={{ stroke: "#e5e7eb" }}
                            minTickGap={32}
                            scale="time"
                        />
                        <YAxis
                            // Zero-based even when open-ended: the distance from
                            // the axis is the magnitude a reader compares across
                            // harnesses.
                            domain={format ? [0, "auto"] : [0, 100]}
                            ticks={format ? undefined : [0, 25, 50, 75, 100]}
                            tickFormatter={tickFormat ?? format}
                            tick={{ fontSize: 11, fill: "#6b7280" }}
                            tickLine={false}
                            axisLine={false}
                            width={format ? 48 : 36}
                        />
                        <Tooltip
                            content={
                                <HarnessTooltip
                                    series={series}
                                    suffix={suffix}
                                    emptyText={emptyText}
                                    format={format}
                                    secondary={(harness, ms) => {
                                        const p = pointAt.get(`${harness}|${ms}`);
                                        return p ? (secondary?.(p) ?? null) : null;
                                    }}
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
                                // Rows are interleaved across harnesses, so "no
                                // value here" usually means "another harness's
                                // run". A run with no value for this metric is
                                // absent from the pivot, so it reads as a bridged
                                // gap rather than a fabricated 0.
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
