"use client";

import { type ReactNode, useState } from "react";
import type {
    ArtifactRef,
    ConversationTurn,
    CriterionResult,
    FlowDebugResult,
    MessageEvent,
    MessageToolUse,
    SubAgentTotals,
    TaskDetail,
    TokenTotals,
    ToolCall,
} from "@/lib/runs";
import { measuredToolExecutionMs, toolExecutionMs } from "@/lib/timing";
import {
    type PerMessageImpact,
    buildThinkingModel,
    projectPerMessage,
} from "@/lib/thinkingSim";
import { fmtCompact, fmtUsd } from "@/lib/format";
import { percentile } from "@/lib/stats";
import { tokenBucketUsd, type TokenKind } from "@/lib/pricing";
import { TOKEN_COLUMN_HELP } from "@/app/_components/col-help";
import { type Unit, UnitToggle } from "@/app/_components/unit-toggle";
import { withSource } from "@/app/_lib/source-param";
import { TableScroll } from "@/app/_components/scroll-table";
import { StatusPill } from "@/lib/pills";
import { displayedTurns } from "@/lib/turns";
import { Expandable, KindChip, ResultPill, ToolChip } from "./_chips";
import { ThinkingSimulator } from "./thinking-simulator";

// Thresholds for "this is slow" highlighting on the message timeline.
// Generation > 10 s is unusual: turn 1 priming is ~7 s, steady state is ~2-3 s.
// Tool execution > 5 s is the bar Anthropic SDK uses internally as "slow tool".
const SLOW_GEN_MS = 10_000;
const SLOW_TOOL_MS = 5_000;

export function FlowDebugSection({ flowDebug }: { flowDebug: FlowDebugResult }) {
    return (
        <section className="space-y-2">
            <div className="flex items-center gap-3">
                <h2 className="text-sm font-semibold text-gray-900">
                    Flow debug elements ({flowDebug.elements.length})
                </h2>
                {flowDebug.finalStatus && (
                    <StatusPill status={flowDebug.finalStatus} />
                )}
            </div>
            {flowDebug.elements.length === 0 ? (
                <div className="text-sm text-gray-500">
                    no element executions
                </div>
            ) : (
                <TableScroll>
                    <table className="w-full text-sm">
                        <thead>
                            <tr className="bg-gray-50 border-b border-gray-200 text-left text-gray-600">
                                <th className="py-2 px-3 font-medium">
                                    Element
                                </th>
                                <th className="py-2 px-3 font-medium">Type</th>
                                <th className="py-2 px-3 font-medium">
                                    Status
                                </th>
                                <th className="py-2 px-3 font-medium">
                                    Output / error
                                </th>
                            </tr>
                        </thead>
                        <tbody>
                            {flowDebug.elements.map((e) => (
                                <tr
                                    key={e.elementId}
                                    className="border-b border-gray-100 last:border-b-0"
                                >
                                    <td className="py-2 px-3 font-medium text-gray-900 font-mono text-xs">
                                        {e.elementId}
                                    </td>
                                    <td className="py-2 px-3 text-gray-500 text-xs">
                                        {e.elementType ?? "—"}
                                    </td>
                                    <td className="py-2 px-3">
                                        <StatusPill status={e.status} />
                                    </td>
                                    <td className="py-2 px-3 text-xs text-gray-700 font-mono break-all">
                                        {e.errorMessage ? (
                                            <span className="text-red-700">
                                                {e.errorMessage}
                                            </span>
                                        ) : (
                                            (e.outputPreview ?? "—")
                                        )}
                                    </td>
                                </tr>
                            ))}
                        </tbody>
                    </table>
                </TableScroll>
            )}
        </section>
    );
}

export function CriteriaSection({
    criteria,
    title = "Success criteria",
    diagnostic = false,
}: {
    criteria: CriterionResult[];
    title?: string;
    diagnostic?: boolean;
}) {
    return (
        <section className="space-y-2">
            <h2 className="text-sm font-semibold text-gray-900">
                {title} ({criteria.length})
                {!diagnostic && criteria.some((c) => !c.gating) && (
                    <span className="ml-2 font-normal text-gray-500">
                        {criteria.filter((c) => !c.gating).length}{" "}
                        informational
                    </span>
                )}
            </h2>
            {diagnostic && (
                <p className="text-xs text-gray-500">
                    Diagnostic evidence collected after the agent failed. It
                    does not affect status, score, or pass/fail gating.
                </p>
            )}
            <div className="space-y-2">
                {criteria.map((c, i) => {
                    // Compare against the criterion's own threshold, not === 1:
                    // fractional criteria pass below 1.0 (default threshold 0.9).
                    const passed = (c.score ?? 0) >= c.passThreshold;
                    const evaluated = c.evaluationStatus === "evaluated";
                    return (
                        <Expandable
                            key={i}
                            header={
                                <div className="flex items-center gap-3">
                                    {evaluated ? (
                                        <ResultPill
                                            passed={passed}
                                            gating={c.gating}
                                        />
                                    ) : (
                                        <span className="inline-flex rounded-full bg-gray-100 px-2 py-0.5 text-xs font-medium text-gray-600">
                                            NOT EVALUATED
                                        </span>
                                    )}
                                    <span className="text-sm text-gray-900">
                                        {c.description ??
                                            c.criterionType ??
                                            `criterion ${i + 1}`}
                                    </span>
                                    <span className="ml-auto text-xs text-gray-500 tabular-nums">
                                        {evaluated
                                            ? `score ${c.score ?? "—"}`
                                            : "no score"}
                                    </span>
                                </div>
                            }
                        >
                            {c.details && (
                                <pre className="whitespace-pre-wrap text-xs text-gray-800 bg-gray-50 p-3 rounded border border-gray-200 overflow-x-auto font-mono">
                                    {c.details}
                                </pre>
                            )}
                            {c.error && (
                                <pre className="whitespace-pre-wrap text-xs text-red-700 bg-red-50 p-3 rounded border border-red-200 mt-2 overflow-x-auto font-mono">
                                    {c.error}
                                </pre>
                            )}
                        </Expandable>
                    );
                })}
                {criteria.length === 0 && (
                    <div className="text-sm text-gray-500">
                        no criteria recorded
                    </div>
                )}
            </div>
        </section>
    );
}

export function ToolTimelineSection({
    toolCalls,
    finalAssistantText,
}: {
    toolCalls: ToolCall[];
    finalAssistantText: string | null;
}) {
    const toolCount = toolCalls.length;
    const hasFinalReply = finalAssistantText != null;
    // Single source of truth for the visible turn count, shared with
    // grid / trends / detail-page TURNS stat. SDK num_turns is not
    // consulted — a "turn" is one rendered row.
    const headerCount =
        displayedTurns(toolCount, hasFinalReply) ?? toolCount;
    const finalIndex = toolCount + 1;
    return (
        <section className="space-y-2">
            <h2 className="text-sm font-semibold text-gray-900">
                Turn timeline ({headerCount})
            </h2>
            <Expandable
                header={
                    <span className="text-sm text-gray-700">
                        {toolCount} tool call{toolCount === 1 ? "" : "s"} in order
                        {hasFinalReply ? " + final reply" : ""}
                    </span>
                }
            >
                <ol className="space-y-1 text-xs font-mono">
                    {toolCalls.map((t) => (
                        <li
                            key={t.index}
                            className="flex items-start gap-2 py-0.5"
                        >
                            <span className="text-gray-400 tabular-nums w-6 text-right shrink-0">
                                {t.index}.
                            </span>
                            <span className="shrink-0">
                                <ToolChip tool={t.tool} />
                            </span>
                            <span className="text-gray-700 truncate">
                                {t.summary}
                            </span>
                        </li>
                    ))}
                    {hasFinalReply && (
                        <li
                            key="final-reply"
                            className="flex items-start gap-2 py-0.5"
                        >
                            <span className="text-gray-400 tabular-nums w-6 text-right shrink-0">
                                {finalIndex}.
                            </span>
                            <span className="shrink-0">
                                <span className="inline-flex items-center rounded bg-gray-100 px-1.5 py-0.5 text-[10px] font-medium text-gray-600">
                                    Reply
                                </span>
                            </span>
                            <span className="text-gray-700 whitespace-pre-wrap break-words">
                                {finalAssistantText}
                            </span>
                        </li>
                    )}
                </ol>
            </Expandable>
        </section>
    );
}

// Sign-aware: the Unaccounted residual goes negative when generation and tool
// execution overlap (parallel tool calls, or Antigravity closing a tool inside
// a generation window), and "-1.2s" reads as an overlap where "-1200ms" reads
// as a formatting bug.
function fmtMs(ms: number | null): string {
    if (ms == null) return "—";
    const sign = ms < 0 ? "-" : "";
    const abs = Math.abs(ms);
    if (abs >= 60_000) return `${sign}${(abs / 60_000).toFixed(1)}m`;
    if (abs >= 1_000) return `${sign}${(abs / 1_000).toFixed(1)}s`;
    return `${sign}${Math.round(abs)}ms`;
}

const SWATCH = {
    startup: "bg-indigo-300",
    generation: "bg-studio-blue",
    tool: "bg-sky-300",
    teardown: "bg-indigo-200",
    unaccounted: "bg-amber-300",
    setup: "bg-gray-400",
    grading: "bg-gray-300",
    other: "bg-gray-200",
};

function StripCell({
    label,
    title,
    swatch,
    strong = false,
    valueClass,
    children,
}: {
    label: string;
    title?: string;
    swatch?: string;
    strong?: boolean;
    valueClass?: string;
    children: ReactNode;
}) {
    return (
        <div title={title} className="flex items-baseline gap-1.5 whitespace-nowrap">
            <div
                className={`flex items-center gap-1 ${strong ? "text-gray-700 font-semibold" : "text-gray-500"}`}
            >
                {swatch && (
                    <span aria-hidden="true" className={`inline-block h-2 w-2 rounded-sm ${swatch}`} />
                )}
                {label}
            </div>
            <div className={valueClass ?? (strong ? "text-gray-900 font-semibold" : "text-gray-900 font-medium")}>
                {children}
            </div>
        </div>
    );
}

function SplitCell({
    label,
    ms,
    totalMs,
    valueClass = "text-gray-800 font-medium",
}: {
    label: string;
    ms: number;
    totalMs: number;
    valueClass?: string;
}) {
    return (
        <div className="flex items-baseline gap-1 whitespace-nowrap">
            <div className="text-gray-500">{label}</div>
            <div className={valueClass}>
                {fmtMs(ms)}
                {totalMs > 0 && <ShareOf share={ms / totalMs} />}
            </div>
        </div>
    );
}

// Widths are flex-grow weights, so negative residuals (overlap) and unmeasured
// buckets simply drop out instead of skewing the rest.
function TimeBar({
    groups,
}: {
    groups: { label: string; ms: number | null; swatch: string }[][];
}) {
    const shown = groups
        .map((g) => g.filter((s): s is { label: string; ms: number; swatch: string } => s.ms != null && s.ms > 0))
        .filter((g) => g.length > 0);
    if (shown.length === 0) return null;
    return (
        <div aria-hidden="true" className="flex h-2.5 w-full gap-0.5">
            {shown.map((g, i) => (
                <div
                    key={i}
                    className="flex overflow-hidden rounded-sm"
                    style={{ flex: `${g.reduce((a, s) => a + s.ms, 0)} 1 0` }}
                >
                    {g.map((s) => (
                        <div
                            key={s.label}
                            title={`${s.label} ${fmtMs(s.ms)}`}
                            className={s.swatch}
                            style={{ flex: `${s.ms} 1 0` }}
                        />
                    ))}
                </div>
            ))}
        </div>
    );
}

function ShareOf({ share }: { share: number | null }) {
    if (share == null) return null;
    return (
        <span className="text-gray-400">
            {" "}
            ({Math.round(share * 100)}%)
        </span>
    );
}

function fmtTokens(n: number | null): string {
    if (n == null) return "—";
    if (n === 0) return "0";
    if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
    if (n >= 10_000) return `${(n / 1_000).toFixed(0)}k`;
    if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
    return n.toString();
}

// Shared grid template for the message-timeline table. The header row uses
// these exact columns, and every message summary row aligns to them.
const MSG_GRID =
    "grid items-center gap-2 px-2 py-1 " +
    "grid-cols-[1.5rem_2.5rem_3.5rem_3.5rem_3.5rem_minmax(0,1fr)_3.5rem_3.5rem_3.5rem_3.5rem_4.5rem]";

// Per-message Cost tooltip (grid-specific: this is a rate-derived per-call
// figure, not the SDK's cumulative per-turn cost). Token-column copy is shared
// via TOKEN_COLUMN_HELP so the timeline and the run grid stay consistent.
const MESSAGE_COST_HELP =
    "Per-message cost: this message's recorded tokens priced at list rates — the cost of this single API call. The SDK reports only a cumulative per-turn figure, so these need not sum exactly to the task's total cost (the authoritative SDK number) shown above. For a harness that reports a real per-turn cost on an unpriced model (e.g. Pi on an open-weight model), the turn's real cost is instead apportioned across its rows by token share, so those rows DO sum to the turn total. Blank only when neither a list price nor a real turn cost is available, or no per-message tokens were recorded.";

const FIRST_OUTPUT_HELP =
    "Time from the start of this message's model request to its first output item, with the retries inside that request. Gen normally includes this wait (on the first message of a turn it can be in Startup instead), so do not add the two. — means not measured. See docs/agents/HARNESS_PARITY.md.";

function messageKind(blockTypes: MessageEvent["blockTypes"]): string {
    const set = new Set(blockTypes);
    if (set.size === 0) return "EMPTY";
    if (set.size === 1) {
        const only = blockTypes[0];
        return only === "thinking" ? "THINKING" : only === "tool_use" ? "TOOL" : "TEXT";
    }
    return "MIXED";
}

function kindBadgeClass(kind: string): string {
    switch (kind) {
        case "THINKING":
            return "bg-purple-100 text-purple-700 border-purple-200";
        case "TOOL":
            return "bg-blue-100 text-blue-700 border-blue-200";
        case "TEXT":
            return "bg-green-100 text-green-700 border-green-200";
        case "MIXED":
            return "bg-amber-100 text-amber-700 border-amber-200";
        default:
            return "bg-gray-100 text-gray-600 border-gray-200";
    }
}

export function MessageTimelineSection({
    messages,
    subAgentUsageByToolId = {},
    impactByIndex,
    taskDurationSeconds,
    agentSeconds,
    harnessStartupMs,
    harnessTeardownMs,
    storedToolMs,
    setupMs,
    gradingMs,
}: {
    messages: MessageEvent[];
    // Per-Agent-call sub-agent token breakdown (input/output/cache-create/
    // cache-read), keyed by the spawning tool_use_id. Surfaced on each Agent
    // call's result row.
    subAgentUsageByToolId?: Record<string, SubAgentTotals>;
    // Projected per-message token delta from the cost simulator's levers, keyed
    // by message index. Renders an inline Δ badge on each affected row. Empty
    // (no badges) when levers sit at as-run, or undefined when no simulator.
    impactByIndex?: Map<number, PerMessageImpact>;
    // The task's recorded wall clock, so the strip can show what generation +
    // tool execution do NOT account for. Null/absent on a run predating
    // duration capture — the cell then renders "—" rather than a fake residual.
    taskDurationSeconds?: number | null;
    // The agent's turns, summed. Absent on a run without per-turn durations,
    // and the strip then falls back to one task-wide residual.
    agentSeconds?: number | null;
    // The turn-level head and tail, summed over the task's turns: wall clock
    // before the first generation window opened and after the last one closed.
    // Turn-scoped, so they cannot be derived from the per-message stream the
    // other stats come from. Null/absent on a run predating the capture, and
    // the cells then read "—" while Unaccounted keeps exactly its old meaning.
    harnessStartupMs?: number | null;
    harnessTeardownMs?: number | null;
    // The tool bucket as the HARNESS recorded it, summed over the task's turns
    // (`TurnRecord.tool_union_ms`). Preferred over recomputing it from the
    // message stream, because the collector wrote it from the same span set it
    // measured the head and the tail against — reading it is how this cell and
    // the harness are guaranteed to agree rather than merely observed to.
    // Null/absent on a run predating the field, and the cell then computes the
    // union itself; the two agree by construction, since `toolExecutionMs`
    // applies the same bounded-spans-only policy as the Python selector.
    storedToolMs?: number | null;
    // TASK-scoped phases either side of the turns: provisioning before the
    // first turn, criteria checking after the last. Named so Unaccounted is a
    // residual instead of a label for the setup phase — it was ~1.9s of known,
    // constant orchestrator cost on every row, which reads as 10% of a 19s
    // task and would read 60% of a 3s one. Null/absent on a run predating the
    // capture, and the cells then read "—" while Unaccounted keeps exactly its
    // old meaning.
    setupMs?: number | null;
    gradingMs?: number | null;
}) {
    // Token columns can be shown as counts or as their estimated USD value.
    const [unit, setUnit] = useState<Unit>("tokens");

    if (messages.length === 0) return null;

    // Group sub-agent emissions under the Agent tool call that spawned them.
    // The conversation is a tree: sub-agent (Task tool) calls bubble up into the
    // flat stream tagged with the spawning tool_use_id (parent_tool_use_id).
    // We key children by that id and render only the main thread at top level;
    // each sub-agent's invocations nest, expandable, under its Agent call.
    const childrenByParent = new Map<string, MessageEvent[]>();
    for (const m of messages) {
        const p = m.parentToolUseId;
        if (typeof p === "string") {
            const arr = childrenByParent.get(p) ?? [];
            arr.push(m);
            childrenByParent.set(p, arr);
        }
    }
    // Sub-agent emissions render nested inside the message that spawned them
    // (see MessageRow).
    const topLevelMessages = messages.filter((m) => m.parentToolUseId == null);
    // Count real generations only — the synthetic reconciliation row is a meta
    // entry, not a message.
    const messageCount = messages.filter((m) => m.role === "assistant").length;

    // Roll-up stats for the summary strip.
    //
    // MAIN THREAD ONLY. A sub-agent's emissions carry a parentToolUseId and
    // are nested under the Agent tool call that spawned them — and that call's
    // own durationMs already spans the sub-agent's entire run, generation and
    // nested tools alike. Summing over every message counts the sub-agent
    // twice: once as generation, once inside its parent's execution. On a 140s
    // task with a 120s Agent call containing 90s of sub-agent generation, the
    // Unaccounted residual came out at -57%.
    const mainThread = messages.filter((m) => m.parentToolUseId == null);
    const generations = mainThread.filter((m) => m.role === "assistant");
    const firstOutputs = generations
        .map((m) => m.firstOutputMs)
        .filter((ms): ms is number => ms != null);
    const totalGenMs = mainThread.reduce((s, m) => s + (m.generationMs ?? 0), 0);
    const thinkingMs = mainThread.reduce((s, m) => s + (m.thinkingMs ?? 0), 0);
    const textMs = mainThread.reduce((s, m) => s + (m.textMs ?? 0), 0);
    const toolGenMs = mainThread.reduce((s, m) => s + (m.toolGenMs ?? 0), 0);
    const mixedMs = mainThread.reduce((s, m) => s + (m.mixedGenMs ?? 0), 0);
    // The UNION of the tool executions, not their sum — concurrent calls
    // occupy the wall clock once. Summing them made Unaccounted negative on
    // any task that ran tools in parallel, reporting overlap as if the
    // harness had lost time.
    //
    // STORED first, computed as the fallback. `?? null` and not `??  computed`
    // in one expression because `storedToolMs` of 0 is a measurement and must
    // win: the harness recorded spans and they occupied no measurable time.
    // Only its ABSENCE (a run predating the field) routes here.
    //
    // The Generation cell below has no stored twin and is deliberately still
    // computed from the messages — the reconciliation entry exists so a
    // consumer sums that stream rather than reading a separate aggregate. The
    // mixed sourcing is intentional; see `sumTurnBuckets` in lib/runs.ts.
    const toolExecMs = storedToolMs ?? measuredToolExecutionMs(mainThread);
    const slowGen = mainThread.filter(
        (m) => (m.generationMs ?? 0) >= SLOW_GEN_MS,
    ).length;
    const slowTool = mainThread.reduce(
        (s, m) =>
            s + m.toolUses.filter((t) => (t.durationMs ?? 0) >= SLOW_TOOL_MS).length,
        0,
    );
    // TINT ONLY. Against the ATTRIBUTABLE part, because an emission no kind
    // could claim would otherwise drag the thinking share down for a reason
    // unrelated to thinking. The DISPLAYED percentages all divide by
    // totalGenMs instead, so the four of them sum to 100% — mixing the two
    // denominators made them sum to 190%.
    const attributableGenMs = totalGenMs - mixedMs;
    const thinkingShare = attributableGenMs > 0 ? thinkingMs / attributableGenMs : 0;

    // With per-turn durations the strip splits into Agent time and Eval
    // overhead, and each group's cells sum to its header. Without them, one
    // residual over the whole task, exactly as older runs published it.
    // Negative residuals mean buckets overlapped and are never clamped.
    const taskMs =
        taskDurationSeconds != null ? taskDurationSeconds * 1000 : null;
    const agentMs = agentSeconds != null ? agentSeconds * 1000 : null;
    const overheadMs =
        taskMs != null && agentMs != null ? taskMs - agentMs : null;
    const agentBucketsMs =
        totalGenMs +
        (toolExecMs ?? 0) +
        (harnessStartupMs ?? 0) +
        (harnessTeardownMs ?? 0);
    const phaseMs = (setupMs ?? 0) + (gradingMs ?? 0);
    const unaccountedMs =
        agentMs != null
            ? agentMs - agentBucketsMs
            : taskMs != null
              ? taskMs - agentBucketsMs - phaseMs
              : null;
    const unaccountedBase = agentMs ?? taskMs;
    const unaccountedShare =
        unaccountedBase != null && unaccountedBase > 0 && unaccountedMs != null
            ? unaccountedMs / unaccountedBase
            : null;
    // In the split, the four buckets tile each turn, so a residual that rounds
    // to 0% is the expected case and only noise.
    const showUnaccounted =
        agentMs == null ||
        unaccountedShare == null ||
        Math.round(unaccountedShare * 100) !== 0;
    const otherOverheadMs = overheadMs != null ? overheadMs - phaseMs : null;
    const shareOfTask = (ms: number | null) =>
        taskMs != null && taskMs > 0 && ms != null ? ms / taskMs : null;

    return (
        <section className="space-y-2">
            <div className="flex items-center justify-between gap-2">
                <h2 className="text-sm font-semibold text-gray-900">
                    Message timeline ({messageCount})
                </h2>
                <UnitToggle value={unit} onChange={setUnit} />
            </div>
            <p className="text-[10px] text-gray-500">
                MIXED = multiple block types · red = slow (gen ≥10s, tool ≥5s)
            </p>
            {/* Task total splits into Agent time and Eval overhead, each
                group's items sum to its header, and the Generation split sums
                to Generation. */}
            <div className="bg-gray-50 border border-gray-200 rounded-lg p-3 tabular-nums space-y-2 text-xs">
                <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
                    <StripCell
                        label="Task total"
                        title="the task's full wall clock: agent time plus eval overhead"
                        strong
                    >
                        {fmtMs(taskMs)}
                    </StripCell>
                    <StripCell
                        label="Slow events"
                        valueClass={
                            slowGen + slowTool > 0
                                ? "text-red-700 font-medium"
                                : "text-gray-900 font-medium"
                        }
                    >
                        {slowGen} gen · {slowTool} tool
                    </StripCell>
                </div>
                {taskMs != null && taskMs > 0 && (
                    <TimeBar
                        groups={[
                            [
                                { label: "Startup", ms: harnessStartupMs ?? null, swatch: SWATCH.startup },
                                { label: "Generation", ms: totalGenMs, swatch: SWATCH.generation },
                                { label: "Tool exec", ms: toolExecMs ?? null, swatch: SWATCH.tool },
                                { label: "Teardown", ms: harnessTeardownMs ?? null, swatch: SWATCH.teardown },
                                { label: "Unaccounted", ms: unaccountedMs, swatch: SWATCH.unaccounted },
                            ],
                            [
                                { label: "Setup", ms: setupMs ?? null, swatch: SWATCH.setup },
                                { label: "Grading", ms: gradingMs ?? null, swatch: SWATCH.grading },
                                { label: "Other", ms: otherOverheadMs, swatch: SWATCH.other },
                            ],
                        ]}
                    />
                )}
                <div className="grid grid-cols-1 md:grid-cols-[minmax(0,3fr)_minmax(0,2fr)] gap-x-6 gap-y-2">
                    <div className="space-y-1">
                        <StripCell
                            label="Agent time"
                            title="the agent's turns, summed: the time the Agent time headline and run card count"
                            strong
                        >
                            {fmtMs(agentMs)}
                            <ShareOf share={shareOfTask(agentMs)} />
                        </StripCell>
                        <div className="flex flex-wrap gap-x-4 gap-y-1">
                            <StripCell label="Startup" swatch={SWATCH.startup} title="wall clock from the turn starting until its first generation window opens. Named for the interval it measures, not for what it contains: CLI boot, provider resolution, request dispatch and, on a harness that opens the window at the first output, the time-to-first-token. Not split further; the First output column shows the wait of each message that has a value. See docs/agents/HARNESS_PARITY.md.">
                                {fmtMs(harnessStartupMs ?? null)}
                            </StripCell>
                            <StripCell label="Generation" swatch={SWATCH.generation} title="model-generation time, split per block kind on the line below">
                                {fmtMs(totalGenMs)}
                            </StripCell>
                            <StripCell label="Tool exec" swatch={SWATCH.tool} title="wall clock the tools occupied — overlapping calls counted once, not twice">
                                {fmtMs(toolExecMs ?? null)}
                            </StripCell>
                            <StripCell label="Teardown" swatch={SWATCH.teardown} title="wall clock after the last generation window closed: SDK/CLI finalization, result assembly and process teardown">
                                {fmtMs(harnessTeardownMs ?? null)}
                            </StripCell>
                            {showUnaccounted && (
                                <StripCell
                                    label="Unaccounted"
                                    swatch={SWATCH.unaccounted}
                                    title={
                                        agentMs != null
                                            ? "agent time minus Startup, Generation, Tool exec and Teardown: intervals inside a turn the harness did not report. Negative means buckets overlapped. Hidden when it rounds to 0%."
                                            : "task wall clock minus every named bucket above. A TRUE residual now that setup and grading are measured: it used to hold the ~1.9s setup phase, a known constant reading as unexplained time. What is left is post_run, sandbox cleanup, simulator calls and any interval the harness did not report."
                                    }
                                    valueClass={
                                        unaccountedMs != null && unaccountedMs < 0
                                            ? "text-amber-700 font-medium"
                                            : unaccountedShare != null && unaccountedShare >= 0.25
                                              ? "text-red-700 font-medium"
                                              : "text-gray-900 font-medium"
                                    }
                                >
                                    {fmtMs(unaccountedMs)}
                                    <ShareOf share={unaccountedShare} />
                                </StripCell>
                            )}
                        </div>
                        <div
                            className="flex flex-wrap items-baseline gap-x-3 gap-y-1 border-l-2 border-gray-200 pl-2 text-[10px]"
                            title="how the Generation figure above divides across block kinds. Within an emission that mixed kinds the split is apportioned by content size — an estimate for those emissions, not a measurement. 'unsplit' is time in an emission with no apportionable content at all, so it belongs to no kind."
                        >
                            <div className="text-gray-500">Generation split</div>
                            <SplitCell
                                label="thinking"
                                ms={thinkingMs}
                                totalMs={totalGenMs}
                                valueClass={
                                    thinkingShare >= 0.4
                                        ? "text-red-700 font-medium"
                                        : "text-gray-800 font-medium"
                                }
                            />
                            {/* "tool args", never "tool": this is time the model
                                spent WRITING a tool call, and the Tool exec item
                                above is time the tool spent RUNNING. */}
                            <SplitCell label="tool args" ms={toolGenMs} totalMs={totalGenMs} />
                            <SplitCell label="text" ms={textMs} totalMs={totalGenMs} />
                            {/* NOT "mixed": the legend above already uses MIXED
                                for a message carrying multiple block types. This
                                is the leftover no kind claimed. Backed by
                                MessageEvent.mixedGenMs. */}
                            {mixedMs > 0 && (
                                <SplitCell label="unsplit" ms={mixedMs} totalMs={totalGenMs} />
                            )}
                        </div>
                        {firstOutputs.length > 0 && (
                            <StripCell label="First-output latency" valueClass="text-gray-900 font-medium whitespace-normal" title="median and maximum of the First output column, over the main-thread messages that have a value. These are the recorded values: a message that the cost simulator removes still counts. A request that failed before any output has none, so the longest waits can be missing. Do not compare harnesses with it: each one starts the clock at a different point. See docs/agents/HARNESS_PARITY.md.">
                                median {fmtMs(percentile(firstOutputs, 0.5))} · max{" "}
                                {fmtMs(percentile(firstOutputs, 1))} · {firstOutputs.length} of{" "}
                                {generations.length} messages
                            </StripCell>
                        )}
                    </div>
                    <div className="space-y-1">
                        <StripCell
                            label="Eval overhead"
                            title="task wall clock outside the agent's turns: sandbox setup, pre_run, grading, post_run and cleanup. No skill can change it."
                            strong
                        >
                            {fmtMs(overheadMs)}
                            <ShareOf share={shareOfTask(overheadMs)} />
                        </StripCell>
                        <div className="flex flex-wrap gap-x-4 gap-y-1">
                            <StripCell label="Setup" swatch={SWATCH.setup} title="sandbox provisioning, agent start() and pre_run — everything before the first turn begins. TASK-scoped, so it is NOT one of the turn's four buckets: those tile a single turn and their identity is asserted to the millisecond, while this happens once for a task that may run many turns. It is the orchestrator's own cost, not the harness's — measured at ~1.9s for claude-code and pi alike. Blank on runs recorded before the field existed.">
                                {fmtMs(setupMs ?? null)}
                            </StripCell>
                            <StripCell label="Grading" swatch={SWATCH.grading} title="every success-criteria check this row made, summed — the single-shot check, each dialog turn's check, and the post-failure diagnostic pass. Blank when nothing was graded (coder-eval execute) or on runs recorded before the field existed.">
                                {fmtMs(gradingMs ?? null)}
                            </StripCell>
                            <StripCell
                                label="Other"
                                swatch={SWATCH.other}
                                title="eval overhead minus Setup and Grading: post_run, sandbox cleanup and simulator calls"
                                valueClass={
                                    otherOverheadMs != null && otherOverheadMs < 0
                                        ? "text-amber-700 font-medium"
                                        : "text-gray-900 font-medium"
                                }
                            >
                                {fmtMs(otherOverheadMs)}
                            </StripCell>
                        </div>
                    </div>
                </div>
            </div>
            <TableScroll>
                {/* min-width keeps the fixed grid from crushing on a phone — it
                    scrolls horizontally as a unit instead, with the content
                    column staying readable. */}
                <div className="min-w-[50rem] text-xs font-mono">
                <div
                    className={
                        MSG_GRID +
                        " bg-gray-50 border-b border-gray-200 text-[10px] uppercase tracking-wide text-gray-500 font-sans"
                    }
                >
                    <span aria-hidden="true" />
                    <span className="text-right">#</span>
                    <span className="text-right" title={FIRST_OUTPUT_HELP}>
                        First output
                    </span>
                    <span className="text-right">Gen</span>
                    <span className="text-right">Exec</span>
                    <span>Content</span>
                    <span className="text-right" title={TOKEN_COLUMN_HELP.input}>
                        In
                    </span>
                    <span className="text-right" title={TOKEN_COLUMN_HELP.cr}>
                        Cache R
                    </span>
                    <span className="text-right" title={TOKEN_COLUMN_HELP.cw}>
                        Cache W
                    </span>
                    <span className="text-right" title={TOKEN_COLUMN_HELP.output}>
                        Out
                    </span>
                    <span className="text-right" title={MESSAGE_COST_HELP}>
                        Cost
                    </span>
                </div>
                <ol>
                    {topLevelMessages.map((m) =>
                        m.role === "reconciliation" ? (
                            <ReconciliationRow key={m.index} m={m} unit={unit} />
                        ) : impactByIndex?.get(m.index)?.eliminated ? (
                            // Every tool in this call is skipped → the whole API
                            // call never happens. The simulator already removed its
                            // full footprint (output + own prompt) from the totals,
                            // so the row collapses to a slim "removed" placeholder
                            // rather than a live token line — keeping the index
                            // sequence legible without pretending the call ran.
                            <RemovedRow
                                key={m.index}
                                m={m}
                                impact={impactByIndex.get(m.index)!}
                            />
                        ) : (
                            <MessageRow
                                key={m.index}
                                m={m}
                                unit={unit}
                                childrenByParent={childrenByParent}
                                subAgentUsageByToolId={subAgentUsageByToolId}
                                impactByIndex={impactByIndex}
                            />
                        ),
                    )}
                </ol>
                </div>
            </TableScroll>
        </section>
    );
}

// Short-form a call id for the table (full ids are long provider hashes). Keeps
// the head/tail so a row is still identifiable at a glance. "—" when absent.
function shortCallId(id: string | null): string {
    if (!id) return "—";
    return id.length > 14 ? `${id.slice(0, 6)}…${id.slice(-4)}` : id;
}

function fmtCallTok(n: number | null): string {
    return n != null ? fmtCompact(n) : "—";
}

// Per-call actual cost + cache table, sourced from each turn's
// provider_call_costs audit rows (LiteLLM/open-weight backend). One sub-table
// per turn with calls, plus a per-turn total. Renders nothing on Claude/Bedrock
// runs (empty providerCalls).
export function ProviderCallTableSection({
    providerCalls,
}: {
    providerCalls: TaskDetail["providerCalls"];
}) {
    if (providerCalls.length === 0) return null;
    const totalCalls = providerCalls.reduce((s, t) => s + t.calls.length, 0);
    return (
        <section className="space-y-2">
            <h2 className="text-sm font-semibold text-gray-900">
                Provider calls ({totalCalls})
            </h2>
            <p className="text-[10px] text-gray-500">
                Actual per-call cost + cache captured from the provider (LiteLLM
                backend). The turn total is the real bill.
            </p>
            {providerCalls.map(({ iteration, calls }) => {
                const turnTotal = calls.reduce(
                    (s, c) => s + (c.costUsd ?? 0),
                    0,
                );
                return (
                    <details
                        key={iteration}
                        className="group rounded border border-gray-200"
                    >
                        <summary className="flex cursor-pointer list-none items-center justify-between gap-2 px-3 py-2 text-xs text-gray-600 hover:bg-gray-50 [&::-webkit-details-marker]:hidden">
                            <span>
                                Turn {iteration + 1} · {calls.length} call
                                {calls.length === 1 ? "" : "s"}
                            </span>
                            <span className="tabular-nums text-gray-900">
                                {fmtUsd(turnTotal)}
                            </span>
                        </summary>
                        <TableScroll>
                            <table className="w-full text-sm">
                                <thead>
                                    <tr className="bg-gray-50 border-b border-gray-200 text-left text-gray-600">
                                        <th className="py-2 px-3 font-medium">
                                            Call
                                        </th>
                                        <th className="py-2 px-3 font-medium text-right">
                                            Input
                                        </th>
                                        <th className="py-2 px-3 font-medium text-right">
                                            Cache read
                                        </th>
                                        <th className="py-2 px-3 font-medium text-right">
                                            Cache write
                                        </th>
                                        <th className="py-2 px-3 font-medium text-right">
                                            Output
                                        </th>
                                        <th className="py-2 px-3 font-medium text-right">
                                            Cost ($)
                                        </th>
                                    </tr>
                                </thead>
                                <tbody>
                                    {calls.map((c, i) => (
                                        <tr
                                            key={c.callId ?? i}
                                            className="border-b border-gray-100 last:border-b-0"
                                        >
                                            <td className="py-2 px-3 font-mono text-xs text-gray-900">
                                                {shortCallId(c.callId)}
                                            </td>
                                            <td className="py-2 px-3 text-right tabular-nums text-gray-700">
                                                {fmtCallTok(c.inputTokens)}
                                            </td>
                                            <td className="py-2 px-3 text-right tabular-nums text-amber-700">
                                                {fmtCallTok(c.cacheReadTokens)}
                                            </td>
                                            <td className="py-2 px-3 text-right tabular-nums text-amber-700">
                                                {fmtCallTok(c.cacheWriteTokens)}
                                            </td>
                                            <td className="py-2 px-3 text-right tabular-nums text-gray-700">
                                                {fmtCallTok(c.outputTokens)}
                                            </td>
                                            <td className="py-2 px-3 text-right tabular-nums text-gray-900">
                                                {c.costUsd != null
                                                    ? fmtUsd(c.costUsd)
                                                    : "—"}
                                            </td>
                                        </tr>
                                    ))}
                                    <tr className="border-t border-gray-200 bg-gray-50 font-medium">
                                        <td
                                            className="py-2 px-3 text-xs text-gray-600"
                                            colSpan={5}
                                        >
                                            Turn total
                                        </td>
                                        <td className="py-2 px-3 text-right tabular-nums text-gray-900">
                                            {fmtUsd(turnTotal)}
                                        </td>
                                    </tr>
                                </tbody>
                            </table>
                        </TableScroll>
                    </details>
                );
            })}
        </section>
    );
}

// Owns the cost-simulator lever state and renders BOTH the message timeline and
// the simulator beneath it. Lifting the levers here lets the timeline show each
// message's projected token Δ inline (the "message view" of the diff) driven by
// the very same levers the simulator exposes.
export function CostExplorerSection({
    messages,
    subAgentUsageByToolId = {},
    tokens,
    recordedCostUsd,
    taskDurationSeconds,
    agentSeconds,
    harnessStartupMs,
    harnessTeardownMs,
    storedToolMs,
    setupMs,
    gradingMs,
}: {
    messages: MessageEvent[];
    subAgentUsageByToolId?: Record<string, SubAgentTotals>;
    tokens: TokenTotals;
    recordedCostUsd: number | null;
    // Forwarded verbatim to the timeline's Unaccounted cell.
    taskDurationSeconds?: number | null;
    agentSeconds?: number | null;
    // Forwarded verbatim to the timeline's Startup/Teardown cells.
    harnessStartupMs?: number | null;
    harnessTeardownMs?: number | null;
    storedToolMs?: number | null;
    // Forwarded straight through to MessageTimelineSection — this component
    // renders it and owns no timing of its own.
    setupMs?: number | null;
    gradingMs?: number | null;
}) {
    const [scale, setScale] = useState(1);
    const [toolScale, setToolScale] = useState(1);
    const [skippedTools, setSkippedTools] = useState<Set<string>>(new Set());
    const toggleTool = (toolName: string) => {
        setSkippedTools((prev) => {
            const next = new Set(prev);
            if (next.has(toolName)) next.delete(toolName);
            else next.add(toolName);
            return next;
        });
    };

    // No model → the run can't be projected (unpriced model). The timeline
    // still renders; the simulator + inline deltas are hidden.
    const model = buildThinkingModel(messages, tokens, recordedCostUsd);
    const leversActive =
        model != null &&
        tokens.total > 0 &&
        (scale !== 1 || toolScale !== 1 || skippedTools.size > 0);

    // Per-message projected token deltas, keyed by message index — drives the
    // inline Δ badge on each timeline row. Empty (no badges) at as-run levers.
    const impactByIndex = new Map<number, PerMessageImpact>();
    if (model && leversActive) {
        for (const imp of projectPerMessage(model, scale, toolScale, skippedTools)) {
            impactByIndex.set(imp.messageIndex, imp);
        }
    }

    return (
        <>
            <MessageTimelineSection
                messages={messages}
                subAgentUsageByToolId={subAgentUsageByToolId}
                impactByIndex={impactByIndex}
                taskDurationSeconds={taskDurationSeconds}
                agentSeconds={agentSeconds}
                harnessStartupMs={harnessStartupMs}
                harnessTeardownMs={harnessTeardownMs}
                storedToolMs={storedToolMs}
                setupMs={setupMs}
                gradingMs={gradingMs}
            />
            {model && tokens.total > 0 && (
                <section className="space-y-2">
                    <h2 className="text-sm font-semibold text-gray-900">
                        Cost simulator
                    </h2>
                    <p className="text-[10px] text-gray-500">
                        Project this run&apos;s cost if it had thought more or
                        less, or if tools had returned more or less. Both account
                        for the cache cascade — trimming early content shrinks the
                        transcript every later call re-reads. Drag a lever to see
                        each message&apos;s projected Δ inline in the timeline
                        above.
                    </p>
                    <ThinkingSimulator
                        model={model}
                        scale={scale}
                        setScale={setScale}
                        toolScale={toolScale}
                        setToolScale={setToolScale}
                        skippedTools={skippedTools}
                        toggleTool={toggleTool}
                    />
                </section>
            )}
        </>
    );
}

function firstLine(s: string | null, cap = 100): string {
    if (!s) return "";
    const line = s.split(/\r?\n/)[0].trim();
    return line.length > cap ? line.slice(0, cap - 1) + "…" : line;
}

function summaryPreview(m: MessageEvent): string {
    // One short line for the collapsed row: prefer tool arg, then text, then
    // thinking. Truncated so wide tasks still fit on a single row.
    if (m.toolUses.length > 0) {
        const t = m.toolUses[0];
        const head = firstLine(t.argText ?? t.description ?? t.summary, 90);
        return m.toolUses.length > 1
            ? `${head}   (+${m.toolUses.length - 1} more)`
            : head;
    }
    if (m.text) return firstLine(m.text, 100);
    if (m.thinkingText) return firstLine(m.thinkingText, 100);
    return "";
}

// The RETURN VALUE preview of an Agent (sub-agent) tool call. The sub-agent's
// token buckets are now shown per-call on each SubAgentCallTokensRow inside the
// expansion (where the cost is actually incurred — notably the first call's
// delegation-prompt cache-write), so this row carries only the return preview;
// its token columns stay blank to avoid double-counting the per-call rows.
function SubAgentResultRow({
    preview,
    isError,
}: {
    preview: string | null;
    isError: boolean;
}) {
    return (
        <div className={MSG_GRID + " items-start py-1 bg-studio-blue/[0.03]"}>
            <span aria-hidden="true" />
            <span aria-hidden="true" />
            <span aria-hidden="true" />
            <span aria-hidden="true" />
            <span aria-hidden="true" />
            <div className="min-w-0">
                <div
                    className={
                        "text-[11px] whitespace-pre-wrap break-words border rounded px-2 py-1 " +
                        (isError
                            ? "border-red-200 bg-red-50/40 text-red-800"
                            : "border-gray-100 bg-white text-gray-600")
                    }
                >
                    <span className="text-[10px] uppercase tracking-wide text-gray-400 mr-1">
                        result
                    </span>
                    {preview}
                </div>
            </div>
            <span aria-hidden="true" />
            <span aria-hidden="true" />
            <span aria-hidden="true" />
            <span aria-hidden="true" />
            <span aria-hidden="true" />
        </div>
    );
}

// One API call's OWN token buckets + cost — the complete per-call token line,
// rendered as the lead row inside that call's expansion for BOTH main-thread
// messages and nested sub-agent calls, so every call reads the same way. This is
// the single home for a call's In / Cache R / Cache W / Out / Cost (the
// expandable summary row above no longer repeats the sum). The simulator's
// projected Δ for each bucket shows here too. The block rows below still split
// the call's Out across thinking/text/tool — a breakdown of the Out shown here.
function CallTokensRow({
    m,
    unit,
    impact,
}: {
    m: MessageEvent;
    unit: Unit;
    impact?: PerMessageImpact;
}) {
    const fmtTok = (tokens: number | null, kind: TokenKind) =>
        unit === "usd"
            ? fmtUsd(tokenBucketUsd(m.model, tokens, kind))
            : fmtTokens(tokens);
    return (
        <div className={MSG_GRID + " items-start py-0.5 bg-studio-blue/[0.04]"}>
            <span aria-hidden="true" />
            <span aria-hidden="true" />
            <span aria-hidden="true" />
            <span aria-hidden="true" />
            <span aria-hidden="true" />
            <div className="min-w-0 text-[10px] uppercase tracking-wide text-studio-blue/70">
                call tokens
            </div>
            <TokenDeltaCell
                value={fmtTok(m.inputTokens, "input")}
                delta={impact?.dInput}
                kind="input"
                unit={unit}
                model={m.model}
            />
            <TokenDeltaCell
                value={fmtTok(m.cacheReadTokens, "cacheRead")}
                delta={impact?.dCacheRead}
                kind="cacheRead"
                unit={unit}
                model={m.model}
            />
            <TokenDeltaCell
                value={fmtTok(m.cacheWriteTokens, "cacheWrite")}
                delta={impact?.dCacheWrite}
                kind="cacheWrite"
                unit={unit}
                model={m.model}
            />
            <TokenDeltaCell
                value={fmtTok(m.outputTokens, "output")}
                delta={impact?.dOutput}
                kind="output"
                unit={unit}
                model={m.model}
            />
            <span className="tabular-nums text-right text-gray-600">
                {m.costUsd != null ? fmtUsd(m.costUsd) : "—"}
            </span>
        </div>
    );
}

// One sub-block row inside an expanded MessageRow. Aligns to the same MSG_GRID
// columns as the parent so Gen / Exec / Content / Out line up. The Out cell
// carries the block's own recorded per-emission output_tokens; Cache R / Cache W
// / Cost stay blank — they're per-call (input-side / whole-message) and not
// attributable to an individual block.
function SubRow({
    kind,
    genMs,
    execMs,
    isError,
    toolName,
    outputTokens,
    fmtOut,
    expandable = false,
    children,
}: {
    kind: "thinking" | "tool" | "text";
    genMs: number | null;
    execMs: number | null;
    isError: boolean;
    toolName?: string;
    // Per-block output tokens. For thinking it's the thinking emission's real
    // output_tokens; for text/tool it's an approximation split from the
    // remaining output by gen-time weight. Cache W/R don't apply per-block.
    outputTokens: number | null;
    // Formats the Out cell — token count or estimated USD, matching the row's
    // unit toggle. Passed down so the sub-row aligns with the parent.
    fmtOut: (tokens: number | null) => string;
    // When true, this row is the summary of a nested <details> — a tool call
    // that wraps the child tool rows it spawned. Renders a chevron in the first
    // column that rotates open via the .group-chevron CSS rule.
    expandable?: boolean;
    children: React.ReactNode;
}) {
    const slowExec = (execMs ?? 0) >= SLOW_TOOL_MS;
    const label =
        kind === "thinking" ? (
            <span className="inline-flex items-center rounded border px-1.5 py-0.5 text-[10px] font-medium shrink-0 bg-purple-100 text-purple-700 border-purple-200">
                thinking
            </span>
        ) : kind === "text" ? (
            <span className="inline-flex items-center rounded border px-1.5 py-0.5 text-[10px] font-medium shrink-0 bg-green-100 text-green-700 border-green-200">
                text
            </span>
        ) : (
            <span className="shrink-0 flex items-center gap-1">
                <ToolChip tool={toolName ?? "unknown"} />
                {isError && (
                    <span className="inline-flex items-center rounded border border-red-200 bg-red-50 text-red-700 px-1 py-0.5 text-[10px]">
                        error
                    </span>
                )}
            </span>
        );
    return (
        <div className={MSG_GRID + " items-start"}>
            {expandable ? (
                <span className="group-chevron inline-block w-3 text-studio-blue/70 transition-transform">
                    ▶
                </span>
            ) : (
                <span aria-hidden="true" />
            )}
            <span aria-hidden="true" />
            <span aria-hidden="true" />
            <span className="tabular-nums text-right text-gray-500">
                {fmtMs(genMs)}
            </span>
            <span
                className={
                    "tabular-nums text-right " +
                    (slowExec ? "text-red-700 font-medium" : "text-gray-500")
                }
            >
                {execMs != null ? fmtMs(execMs) : "—"}
            </span>
            <div className="min-w-0 space-y-1">
                <div>{label}</div>
                {children}
            </div>
            <span aria-hidden="true" />
            <span aria-hidden="true" />
            <span aria-hidden="true" />
            <span className="tabular-nums text-right text-gray-500">
                {fmtOut(outputTokens)}
            </span>
            <span aria-hidden="true" />
        </div>
    );
}

// The inner rows of a message — thinking, each tool call, and trailing text —
// rendered without a message-level header or expand toggle. Used both inside an
// expanded MessageRow and, FLATTENED, for a sub-agent's bubbled emissions: a
// child message whose tools have no children of their own shows its tool rows
// directly (no per-message disclosure), while a tool that DID spawn children
// stays an expandable group. Recurses via itself, so only child-bearing tool
// calls ever carry a chevron.
function MessageBody({
    m,
    unit,
    childrenByParent,
    subAgentUsageByToolId = {},
    impactByIndex,
}: {
    m: MessageEvent;
    unit: Unit;
    childrenByParent: Map<string, MessageEvent[]>;
    subAgentUsageByToolId?: Record<string, SubAgentTotals>;
    // Projected per-message Δ keyed by message index — threaded down so each
    // nested sub-agent call's CallTokensRow shows its own bucket deltas too.
    impactByIndex?: Map<number, PerMessageImpact>;
}) {
    const fmtTok = (tokens: number | null, kind: TokenKind) =>
        unit === "usd"
            ? fmtUsd(tokenBucketUsd(m.model, tokens, kind))
            : fmtTokens(tokens);
    const fmtOut = (tokens: number | null) => fmtTok(tokens, "output");
    const thinkingRow = m.thinkingText ? (
        <SubRow
            key="thinking"
            kind="thinking"
            genMs={m.thinkingMs}
            execMs={null}
            isError={false}
            outputTokens={m.thinkingOutputTokens}
            fmtOut={fmtOut}
        >
            <div className="text-gray-600 whitespace-pre-wrap break-words">
                {m.thinkingText}
            </div>
        </SubRow>
    ) : null;
    const textRow = m.text ? (
        <SubRow
            key="text"
            kind="text"
            genMs={m.textMs}
            execMs={null}
            isError={false}
            outputTokens={m.textOutputTokens}
            fmtOut={fmtOut}
        >
            <div className="text-gray-700 whitespace-pre-wrap break-words">
                {m.text}
            </div>
        </SubRow>
    ) : null;
    const renderTool = (t: MessageToolUse, i: number) => {
                // Child tool calls this tool spawned (matched by
                // parent_tool_use_id). Any tool with children becomes an
                // expandable group; in practice it's the Agent (sub-agent)
                // tool, but nothing here hardcodes that.
                const kids = t.toolUseId
                    ? childrenByParent.get(t.toolUseId)
                    : undefined;
                const hasKids = !!kids && kids.length > 0;
                // Complete per-sub-agent token breakdown for this Agent call
                // (input/output/cache-create/cache-read), from the
                // tool-result's tool_use_result.usage. When present, this is a
                // sub-agent (Agent-tool) call and its result renders as a grid
                // row with the Cache R / Cache W / Out columns filled.
                const subUsage = t.toolUseId
                    ? subAgentUsageByToolId[t.toolUseId]
                    : undefined;
                // Inline result for ordinary tools (Bash/Write/…): a block
                // inside the call's Content cell, no token columns of its own.
                const inlineResultBlock = t.resultPreview ? (
                    <div
                        className={
                            "mt-1 text-[11px] whitespace-pre-wrap break-words border rounded px-2 py-1 " +
                            (t.isError
                                ? "border-red-200 bg-red-50/40 text-red-800"
                                : "border-gray-100 bg-white text-gray-600")
                        }
                    >
                        <span className="text-[10px] uppercase tracking-wide text-gray-400 mr-1">
                            result
                        </span>
                        {t.resultPreview}
                    </div>
                ) : null;
                // Tool chip + args. Reused whether the row is a plain SubRow or
                // the summary of an expandable group.
                const callBody = (
                    <>
                        {t.description && (
                            <div className="text-gray-500 italic mb-1">
                                {t.description}
                            </div>
                        )}
                        {t.argText && (
                            <div className="text-gray-800 whitespace-pre-wrap break-all bg-white border border-gray-200 rounded px-2 py-1">
                                {t.argText}
                            </div>
                        )}
                    </>
                );
                // The call's result, rendered below it (and below any expanded
                // child rows). Sub-agent → token-bearing grid row; ordinary tool
                // with bubbled children → the inline block.
                const resultBelow = subUsage ? (
                    <SubAgentResultRow
                        preview={t.resultPreview}
                        isError={t.isError}
                    />
                ) : (
                    hasKids &&
                    inlineResultBlock && (
                        <div className="border-l-2 border-studio-blue/40 pl-2 py-1">
                            {inlineResultBlock}
                        </div>
                    )
                );
                return (
                    <div
                        key={`${m.index}-tool-${i}`}
                        className="divide-y divide-gray-100"
                    >
                        {hasKids ? (
                            // Tool call that spawned children: collapsed by
                            // default. The call row is the <summary>; expanding
                            // it reveals the child tool rows, rendered FLAT (no
                            // per-message disclosure) so a childless sub-tool
                            // never gets its own toggle.
                            <details className="group/grouped">
                                <summary className="list-none [&::-webkit-details-marker]:hidden cursor-pointer hover:bg-gray-50">
                                    <SubRow
                                        kind="tool"
                                        genMs={t.genMs}
                                        execMs={t.durationMs}
                                        isError={t.isError}
                                        toolName={t.toolName}
                                        outputTokens={t.outputTokens}
                                        fmtOut={fmtOut}
                                        expandable
                                    >
                                        {callBody}
                                    </SubRow>
                                </summary>
                                <ol className="border-l-2 border-studio-blue/40 bg-studio-blue/[0.03] divide-y divide-gray-100">
                                    {kids.map((c) => (
                                        <li key={c.index}>
                                            <CallTokensRow
                                                m={c}
                                                unit={unit}
                                                impact={impactByIndex?.get(
                                                    c.index,
                                                )}
                                            />
                                            <MessageBody
                                                m={c}
                                                unit={unit}
                                                childrenByParent={
                                                    childrenByParent
                                                }
                                                subAgentUsageByToolId={
                                                    subAgentUsageByToolId
                                                }
                                                impactByIndex={impactByIndex}
                                            />
                                        </li>
                                    ))}
                                </ol>
                            </details>
                        ) : (
                            <SubRow
                                kind="tool"
                                genMs={t.genMs}
                                execMs={t.durationMs}
                                isError={t.isError}
                                toolName={t.toolName}
                                outputTokens={t.outputTokens}
                                fmtOut={fmtOut}
                            >
                                {callBody}
                                {/* Ordinary tool with no children: result is
                                    inline in the Content cell. Sub-agent results
                                    render as a grid row below instead. */}
                                {!subUsage && inlineResultBlock}
                            </SubRow>
                        )}
                        {resultBelow}
                    </div>
                );
    };
    // Render blocks in their actual emission order (content_blocks sequence),
    // interleaving text and tool calls instead of forcing thinking→tools→text.
    // thinking/text are aggregated per message, so each renders once at its
    // first occurrence while tool_use blocks consume `toolUses` in order.
    const ordered: ReactNode[] = [];
    let toolIdx = 0;
    let thinkingDone = false;
    let textDone = false;
    for (const bt of m.blockTypes) {
        if (bt === "thinking") {
            if (!thinkingDone && thinkingRow) ordered.push(thinkingRow);
            thinkingDone = true;
        } else if (bt === "text") {
            if (!textDone && textRow) ordered.push(textRow);
            textDone = true;
        } else if (bt === "tool_use") {
            const t = m.toolUses[toolIdx++];
            if (t) ordered.push(renderTool(t, toolIdx - 1));
        }
    }
    return <>{ordered}</>;
}

// The synthetic reconciliation entry rendered as its own timeline row: tokens
// the agent billed but never surfaced as a generation, booked so the stream's
// token columns sum to the run total. Not expandable (no body), amber-tinted to
// read as a meta row rather than a real LLM call.
function ReconciliationRow({ m, unit }: { m: MessageEvent; unit: Unit }) {
    const fmtTok = (tokens: number | null, kind: TokenKind) =>
        unit === "usd" ? fmtUsd(tokenBucketUsd(m.model, tokens, kind)) : fmtTokens(tokens);
    return (
        <li className="border-b last:border-b-0 border-amber-200 bg-amber-50/40">
            <div className={MSG_GRID + " py-1"}>
                <span aria-hidden="true" />
                <span className="text-amber-700 tabular-nums text-right">{m.index}</span>
                <span className="text-right text-gray-400">—</span>
                <span className="text-right text-gray-400">—</span>
                <span className="text-right text-gray-400">—</span>
                <span className="flex items-center gap-2 min-w-0">
                    <span className="inline-flex items-center rounded border border-amber-300 bg-amber-100 text-amber-800 px-1.5 py-0.5 text-[10px] font-medium shrink-0">
                        RECONCILE
                    </span>
                    <span
                        className="text-amber-800/90 truncate min-w-0 font-sans"
                        title={m.note ?? undefined}
                    >
                        {m.note ?? "Tokens billed but not surfaced as a generation."}
                    </span>
                </span>
                <span className="tabular-nums text-right text-amber-700">
                    {fmtTok(m.inputTokens, "input")}
                </span>
                <span className="tabular-nums text-right text-amber-700">
                    {fmtTok(m.cacheReadTokens, "cacheRead")}
                </span>
                <span className="tabular-nums text-right text-amber-700">
                    {fmtTok(m.cacheWriteTokens, "cacheWrite")}
                </span>
                <span className="tabular-nums text-right text-amber-700">
                    {fmtTok(m.outputTokens, "output")}
                </span>
                <span className="tabular-nums text-right text-amber-700">
                    {m.costUsd != null ? fmtUsd(m.costUsd) : "—"}
                </span>
            </div>
        </li>
    );
}

// A turn the simulator eliminated (all its tools skipped): the generation never
// happens, so its row collapses to a single struck-through line. The token
// columns read "—" because the call's whole footprint (output + its own prompt
// re-read) has been removed from the projected totals — this isn't a row with
// zeroed numbers, it's a row that no longer exists.
function RemovedRow({ m, impact }: { m: MessageEvent; impact: PerMessageImpact }) {
    const tools = impact.toolNames.length > 0 ? impact.toolNames.join(", ") : "tool";
    return (
        <li className="border-b last:border-b-0 border-gray-100 bg-gray-50/60">
            <div className={MSG_GRID + " py-1 text-gray-400"}>
                <span aria-hidden="true" />
                <span className="tabular-nums text-right line-through">
                    {m.index}
                </span>
                <span className="text-right">—</span>
                <span className="text-right">—</span>
                <span className="text-right">—</span>
                <span className="flex items-center gap-2 min-w-0">
                    <span className="inline-flex items-center rounded border border-gray-300 bg-gray-100 text-gray-500 px-1.5 py-0.5 text-[10px] font-medium shrink-0 font-sans">
                        removed
                    </span>
                    <span className="truncate min-w-0 line-through font-sans">
                        turn skipped ({tools})
                    </span>
                </span>
                <span className="text-right">—</span>
                <span className="text-right">—</span>
                <span className="text-right">—</span>
                <span className="text-right">—</span>
                <span className="text-right">—</span>
            </div>
        </li>
    );
}

// A token-column cell that renders the message's recorded value and, when the
// cost simulator's levers are off as-run, the projected Δ for THAT bucket on a
// second line below — in the same unit as the column (tokens or USD). Green =
// cheaper, rose = dearer; hidden when the bucket doesn't move.
function TokenDeltaCell({
    value,
    delta,
    kind,
    unit,
    model,
}: {
    value: string;
    delta: number | undefined; // projected Δ in tokens for this bucket
    kind: TokenKind;
    unit: Unit;
    model: string | null;
}) {
    const d = delta ?? 0;
    const show = Math.abs(d) >= 1;
    const cheaper = d < 0;
    const usd = unit === "usd" ? tokenBucketUsd(model, d, kind) : null;
    const text = !show
        ? null
        : unit === "usd"
          ? fmtUsd(Math.abs(usd ?? 0))
          : fmtCompact(Math.round(Math.abs(d)));
    return (
        <span className="text-right text-gray-600 leading-tight">
            <span className="tabular-nums block">{value}</span>
            {show && (
                <span
                    className={
                        "tabular-nums block text-[10px] font-medium " +
                        (cheaper ? "text-emerald-600" : "text-rose-600")
                    }
                >
                    {cheaper ? "−" : "+"}
                    {text}
                </span>
            )}
        </span>
    );
}

function MessageRow({
    m,
    unit,
    childrenByParent,
    subAgentUsageByToolId = {},
    impactByIndex,
}: {
    m: MessageEvent;
    unit: Unit;
    // Maps a sub-agent-spawn tool_use_id → the emissions that ran inside that
    // sub-agent. Lets a message render its sub-agents' rows nested between the
    // spawning Agent call and that call's result. Empty when no sub-agent ran.
    childrenByParent: Map<string, MessageEvent[]>;
    // Per-Agent-call sub-agent token breakdown (input/output/cache-create/
    // cache-read), keyed by tool_use_id. Shown on the Agent call's result row.
    subAgentUsageByToolId?: Record<string, SubAgentTotals>;
    // Projected per-message Δ keyed by message index. This row's own Δ shows on
    // its CallTokensRow; the map is threaded down so nested sub-agent calls show
    // theirs too.
    impactByIndex?: Map<number, PerMessageImpact>;
}) {
    const impact = impactByIndex?.get(m.index);
    // Token columns render as counts or, in USD mode, the estimated dollar
    // value of that bucket priced from this message's model.
    const kind = messageKind(m.blockTypes);
    const slowGen = (m.generationMs ?? 0) >= SLOW_GEN_MS;
    const slowTool = m.toolUses.some((t) => (t.durationMs ?? 0) >= SLOW_TOOL_MS);
    const hasErrorTool = m.toolUses.some((t) => t.isError);
    const preview = summaryPreview(m);
    // UNION, not sum — and through the same helper the rollup strip uses, so
    // the row and the header cannot answer one question two ways. Summing
    // double-books concurrent calls: one measured antigravity turn issued two
    // `sleep 2` Bash calls overlapping almost entirely, and this cell read
    // 4.1s for 2.1s of wall clock — more tool time in one message than the
    // whole task's Tool exec cell, which is impossible on its face. The old
    // comment here claimed parity with the strip; that stopped being true when
    // `toolExecutionMs` was changed to union and this line was not. Expand the
    // row to see each call's own wall clock: sequential calls still add up to
    // this number, concurrent ones deliberately do not.
    // `measured…`, so a row whose calls were TIMED BUT UNBOUNDED reads "—"
    // rather than "0ms". Under the union policy such a call contributes to no
    // bucket, and claiming it took no time is the one thing that is certainly
    // false. This replaces a `durationMs != null` guard, which asked whether
    // the harness timed anything rather than whether it bounded anything.
    const execMs = measuredToolExecutionMs([m]);
    // Render full body only when something more than the summary exists.
    const hasBody =
        m.toolUses.length > 0 ||
        (m.thinkingText != null && m.thinkingText.length > 0) ||
        (m.text != null && m.text.length > preview.length);
    const rowTint = hasErrorTool
        ? "border-red-100 bg-red-50/30"
        : "border-gray-100";
    return (
        <li className={"border-b last:border-b-0 " + rowTint}>
            <details className="group">
                <summary
                    className={
                        MSG_GRID +
                        " cursor-pointer list-none [&::-webkit-details-marker]:hidden hover:bg-gray-50"
                    }
                >
                    <span
                        aria-hidden="true"
                        className="msg-chevron inline-block w-3 text-gray-400 transition-transform"
                    >
                        ▶
                    </span>
                    <span className="text-gray-500 tabular-nums text-right">
                        {m.index}
                    </span>
                    <span className="tabular-nums text-right text-gray-600">
                        {fmtMs(m.firstOutputMs)}
                    </span>
                    <span
                        className={
                            "tabular-nums text-right " +
                            (slowGen
                                ? "text-red-700 font-medium"
                                : "text-gray-600")
                        }
                    >
                        {fmtMs(m.generationMs)}
                    </span>
                    <span
                        className={
                            "tabular-nums text-right " +
                            (slowTool
                                ? "text-red-700 font-medium"
                                : "text-gray-600")
                        }
                    >
                        {fmtMs(execMs)}
                    </span>
                    <span className="flex items-center gap-2 min-w-0">
                        <span
                            className={
                                "inline-flex items-center rounded border px-1.5 py-0.5 text-[10px] font-medium shrink-0 " +
                                kindBadgeClass(kind)
                            }
                        >
                            {kind}
                        </span>
                        {m.toolUses[0] && (
                            <span className="shrink-0">
                                <ToolChip tool={m.toolUses[0].toolName} />
                            </span>
                        )}
                        {hasErrorTool && (
                            <span className="inline-flex items-center rounded border border-red-200 bg-red-50 text-red-700 px-1 py-0.5 text-[10px] shrink-0">
                                error
                            </span>
                        )}
                        <span className="text-gray-700 truncate min-w-0">
                            {preview}
                        </span>
                        {impact?.eliminated && (
                            <span className="shrink-0 inline-flex items-center rounded border border-orange-200 bg-orange-50 text-orange-700 px-1.5 py-0.5 text-[10px] font-medium font-sans">
                                turn removed
                            </span>
                        )}
                    </span>
                    {/* Token sum + cost intentionally NOT on the expandable
                        summary — they live on the CallTokensRow inside, so each
                        call has one canonical token line. */}
                    <span aria-hidden="true" />
                    <span aria-hidden="true" />
                    <span aria-hidden="true" />
                    <span aria-hidden="true" />
                    <span aria-hidden="true" />
                </summary>
                <div className="border-t border-gray-100 bg-gray-50/40 divide-y divide-gray-100">
                    <CallTokensRow m={m} unit={unit} impact={impact} />
                    {hasBody && (
                        <MessageBody
                            m={m}
                            unit={unit}
                            childrenByParent={childrenByParent}
                            subAgentUsageByToolId={subAgentUsageByToolId}
                            impactByIndex={impactByIndex}
                        />
                    )}
                </div>
            </details>
        </li>
    );
}

// Cap the always-visible list so a task that preserved a large tree (e.g. a
// cloned fixture repo) doesn't render hundreds of rows. Overflow goes behind a
// "show N more" disclosure. sortArtifacts already floats deliverables to top,
// so the capped head holds the rows that matter.
const ARTIFACT_CAP = 50;

function ArtifactList({
    runId,
    items,
    sourceId,
}: {
    runId: string;
    items: ArtifactRef[];
    sourceId: string;
}) {
    return (
        <ul className="divide-y divide-gray-100 border border-gray-200 rounded-lg bg-white">
            {items.map((a) => (
                <li
                    key={a.relPath}
                    className="flex items-center gap-3 px-3 py-2 text-sm"
                >
                    <KindChip kind={a.kind} />
                    <a
                        href={withSource(
                            `/api/file?run=${encodeURIComponent(
                                runId,
                            )}&path=${encodeURIComponent(a.relPath)}`,
                            sourceId,
                        )}
                        className="text-studio-blue hover:underline truncate"
                        download
                    >
                        {a.relPath}
                    </a>
                    <span className="ml-auto text-xs text-gray-500 tabular-nums">
                        {(a.sizeBytes / 1024).toFixed(1)} KB
                    </span>
                </li>
            ))}
        </ul>
    );
}

export function ArtifactsSection({
    runId,
    artifacts,
    sourceId,
}: {
    runId: string;
    artifacts: ArtifactRef[];
    // Artifact relPaths resolve under the source's cache dir, so /api/file needs
    // the same source the task detail was read with.
    sourceId: string;
}) {
    const head = artifacts.slice(0, ARTIFACT_CAP);
    const rest = artifacts.slice(ARTIFACT_CAP);
    return (
        <section className="space-y-2">
            <h2 className="text-sm font-semibold text-gray-900">
                Artifacts ({artifacts.length})
            </h2>
            {artifacts.length === 0 ? (
                <div className="text-sm text-gray-500">none</div>
            ) : (
                <ArtifactList
                    runId={runId}
                    items={head}
                    sourceId={sourceId}
                />
            )}
            {rest.length > 0 && (
                <Expandable
                    header={
                        <span className="text-sm text-gray-700">
                            Show {rest.length} more
                        </span>
                    }
                >
                    <ArtifactList
                        runId={runId}
                        items={rest}
                        sourceId={sourceId}
                    />
                </Expandable>
            )}
        </section>
    );
}

export function ConversationSection({ turns }: { turns: ConversationTurn[] }) {
    return (
        <section className="space-y-2">
            <h2 className="text-sm font-semibold text-gray-900">Conversation</h2>
            <div className="space-y-3">
                {turns.map((t, i) => {
                    const isUser = t.role === "USER";
                    return (
                        <div
                            key={i}
                            className={`flex ${isUser ? "justify-end" : "justify-start"}`}
                        >
                            <div
                                className={`max-w-[80%] rounded-lg border p-3 ${
                                    isUser
                                        ? "bg-gray-50 border-gray-200"
                                        : "bg-studio-blue/5 border-studio-blue/20"
                                }`}
                            >
                                <div className="text-[10px] uppercase tracking-wide text-gray-500 mb-1">
                                    {t.role} · turn {t.turn}
                                    {t.metadata ? ` · ${t.metadata}` : ""}
                                </div>
                                <div className="whitespace-pre-wrap text-sm text-gray-800 leading-relaxed">
                                    {t.text}
                                </div>
                            </div>
                        </div>
                    );
                })}
            </div>
        </section>
    );
}

export function LogTailSection({ log }: { log: string }) {
    return (
        <section className="space-y-2">
            <h2 className="text-sm font-semibold text-gray-900">task.log</h2>
            <Expandable
                header={
                    <span className="text-sm text-gray-700">
                        {log.length.toLocaleString()} bytes
                        <span className="text-gray-400"> · click to view</span>
                    </span>
                }
            >
                <pre className="whitespace-pre-wrap text-xs text-gray-800 bg-gray-50 p-3 rounded border border-gray-200 overflow-x-auto max-h-[600px] overflow-y-auto font-mono">
                    {log}
                </pre>
            </Expandable>
        </section>
    );
}
