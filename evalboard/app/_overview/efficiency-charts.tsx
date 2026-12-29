"use client";

// The overview's efficiency section, tabbed.
//
// Three signals run side by side for now. "Time" is the derived wall-clock line
// (lib/timing.ts): expected seconds per task per harness, computed from that
// task's own passing history by the eval runner and stamped into run.json.
// "Turns" is the hand-written predecessor it is meant to replace, kept visible
// while the new number is being watched rather than trusted. "Cost" is the Time
// ratio in dollars: agent USD of every task that ran over the number that passed.
//
// The tab strip is the seam: retiring the turn budget is deleting the "turns"
// entry from TABS and the TurnBudgetChart import, with no other edit to this
// page. Tab state is local — deliberately not a search param, so switching
// charts never re-renders the server page or perturbs a shared link.

import { useState } from "react";
import { TimePerPassedTaskChart } from "./wall-clock-chart";
import { CostPerPassedTaskChart } from "./cost-chart";
import { TurnBudgetChart } from "./turn-budget-chart";
import type { HarnessChartProps } from "./harness-line-chart";

type TabKey = "time" | "cost" | "turns";

const TABS: Array<{
    key: TabKey;
    label: string;
    heading: string;
    // Hover text on the heading: what the number actually is.
    title: string;
    // Shown under the heading. `scoped` appends the active-filter note.
    blurb: (scoped: boolean) => string;
    render: (props: HarnessChartProps) => React.ReactNode;
}> = [
    {
        key: "time",
        label: "Time",
        heading: "Agent Time per Passed Task",
        title: "Agent wall clock ÷ tasks passed. Counts the agent's turns only: sandbox setup, pre_run, grading and cleanup are excluded. Every task's agent seconds count, failures included; only passes count in the denominator, so a run that fails more reads slower.",
        blurb: (scoped) =>
            "Agent seconds of every task that ran (setup and grading excluded) ÷ the number that passed · hover a point for the share within 2× expected" +
            (scoped ? " · scoped to the active filter" : ""),
        render: (props) => <TimePerPassedTaskChart {...props} />,
    },
    {
        key: "cost",
        label: "Cost",
        heading: "Cost per Passed Task",
        title: "Agent cost (USD) ÷ tasks passed. Check and simulator spend is excluded, except on older runs that recorded only the whole bill. Every task's cost counts, failures included; only passes count in the denominator, so a run that fails more reads dearer. The lower-bound note also counts a task whose check or simulator spend is incomplete. Mature-skipped tasks never ran and leave both sides.",
        blurb: (scoped) =>
            "Agent USD of every task that ran (checks and simulator excluded) ÷ the number that passed · runs with no recorded cost are omitted · hover a point to see if it is a lower bound" +
            (scoped ? " · scoped to the active filter" : ""),
        render: (props) => <CostPerPassedTaskChart {...props} />,
    },
    {
        key: "turns",
        label: "Turns",
        heading: "Within Expected Turns (%)",
        title: "Share of tasks carrying an expected_turns budget whose visible turns stayed within 1.5× it. A budgeted task that failed counts as over budget.",
        blurb: (scoped) =>
            "% of budgeted tasks that stayed within 1.5× their expected turns (a budgeted task that failed counts as over budget) · runs with no budgeted task are omitted rather than plotted at 0" +
            (scoped ? " · scoped to the active filter" : ""),
        render: (props) => <TurnBudgetChart {...props} />,
    },
];

export function EfficiencyCharts({
    scoped = false,
    ...props
}: HarnessChartProps & { scoped?: boolean }) {
    const [active, setActive] = useState<TabKey>(TABS[0].key);
    const tab = TABS.find((t) => t.key === active) ?? TABS[0];
    return (
        <div className="pt-4 mt-2 border-t border-dashed border-gray-200 space-y-1">
            <div className="flex items-start justify-between gap-3">
                <h2
                    className="text-sm font-semibold text-gray-900"
                    title={tab.title}
                >
                    {tab.heading}
                </h2>
                <span
                    className="inline-flex shrink-0 overflow-hidden rounded-md border border-gray-200 text-xs"
                    role="tablist"
                    aria-label="Efficiency metric"
                >
                    {TABS.map((t) => (
                        <button
                            key={t.key}
                            type="button"
                            role="tab"
                            aria-selected={t.key === active}
                            onClick={() => setActive(t.key)}
                            className={`px-2 py-0.5 transition-colors ${
                                t.key === active
                                    ? "bg-studio-blue text-white"
                                    : "bg-white text-gray-600 hover:bg-gray-50"
                            }`}
                        >
                            {t.label}
                        </button>
                    ))}
                </span>
            </div>
            <p className="text-xs text-gray-500">{tab.blurb(scoped)}</p>
            {tab.render(props)}
        </div>
    );
}
