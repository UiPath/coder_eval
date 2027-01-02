import { promises as fs } from "node:fs";
import { epochMs } from "./timing";
import path from "node:path";
import { cache } from "react";
import {
    LOCAL_RUNS_DIR,
    ensureActivationSummary,
    ensureRunAnalysis,
    ensureRunDoctorFile,
    ensureRunExperiment,
    ensureRunMeta,
    ensureRunSummary,
    ensureTaskDir,
    isValidId,
    isValidTaskId,
    listRunIdsLocal,
    listRunIdsRemote,
} from "./blob";
import { DEFAULT_VARIANT_ID, isValidVariantId } from "./variants";
import { DEFAULT_SOURCE, runsDirFor, type Source } from "./sources";
import { DELIVERABLE_KINDS, DELIVERABLE_NAMES } from "./artifact-kinds";
import { messageCostUsd, normalizeModel } from "./pricing";
import {
    DOCTOR_DIR,
    parseDoctorStatus,
    parseFixes,
    parseOpened,
    parseTriage,
    patchIdFromPath,
    patchIds,
    taskAnalysisEnabled,
    type RunDoctor,
} from "./doctor";
import { isInternal } from "./edition";
import { nothingMeasured, unmeasuredVariants, type EvidenceRow } from "./status";

// Resolution order:
//   1. EVALBOARD_LOCAL_RUNS_DIR — local mode, points at a coder_eval runs dir
//      (no blob, no caching).
//   2. EVALBOARD_RUNS_DIR — blob-mode cache override, used when process.cwd()
//      is read-only (e.g., App Service Run From Package).
//   3. ./runs-remote — default blob-mode cache.
//
// This is the BASE cache dir. Every run-scoped read resolves it per source via
// runsDirFor(RUNS_DIR, source), since run ids collide across containers.
export const RUNS_DIR = LOCAL_RUNS_DIR
    ? path.resolve(LOCAL_RUNS_DIR)
    : (process.env.EVALBOARD_RUNS_DIR ??
      path.resolve(process.cwd(), "runs-remote"));

// ---------- Types ----------

export interface ComponentSha {
    name: string; // "coder_eval" | "skills" | "cli"
    sha: string;
    // null when value isn't a real commit (e.g. "unknown", or a package tag
    // like "alpha" since #276 switched to consuming GitHub Packages instead
    // of building from source).
    url: string | null;
}

// Git SHAs are hex, 7-40 chars. Non-matching strings are version labels
// ("alpha", "stable", "v1.2.3") and shouldn't be linked to github.com/.../tree/<x>.
const SHA_RE = /^[0-9a-f]{7,40}$/i;

// A run is one `coder-eval run` invocation. It contains N task results.
// Run-level summary stats. Fields aggregate across all tasks in the run.
export interface RunSummary {
    id: string;
    startTime: string | null;
    endTime: string | null;
    // Sum of per-task durations (compute time). Falls back to wall-clock
    // (run end - run start) when per-task durations are unavailable.
    taskDurationSeconds: number | null;
    tasksRun: number;
    // Rows that actually executed: tasksRun minus the ones the nightly carried
    // forward as mature passes. taskDurationSeconds is the compute time of
    // exactly these, so a UI showing one must be able to name the other.
    tasksExecuted: number;
    tasksSucceeded: number;
    tasksFailed: number;
    tasksError: number;
    tasksNotGraded: number;
    // The pass-rate denominator, read from Python's serialized `tasks_graded`
    // rather than re-derived. Python exposes it as a computed field precisely so
    // consumers stop re-deriving it: two surfaces that each subtract their own
    // way is how the same run gets published with two different numbers.
    // Falls back to tasksRun - tasksNotGraded for a run.json that predates it.
    tasksGraded: number;
    totalCostUsd: number | null;
    componentShas: ComponentSha[];
    // What actually produced this run, for the run header. `harness` is the
    // coder-eval AgentKind from the RunConfig stamp (falling back to the per-task
    // agent_config vote); null only when no row names one.
    harness: string | null;
    // Dominant per-task `model_used`, with how many distinct models the run
    // touched. Normally 1 — a run is one model — but an A/B experiment fans
    // variants across models in a single run, and a header claiming one model
    // would be wrong there, so the count is carried and surfaced.
    model: string | null;
    modelCount: number;
}

export interface TaskResultSummary {
    taskId: string;
    // Experiment arm this row belongs to. A run with variants writes one row per
    // (task, variant, replicate) and stores each arm's content under its own
    // <runId>/<variantId>/ subtree, so this — not taskId alone — is what tells
    // two arms of the same task apart. Null on a mature carry-forward row; every
    // reader falls back to DEFAULT_VARIANT_ID, which is the segment a single-arm
    // run writes anyway.
    variantId: string | null;
    // Replicate index of this row, or null when repeats are disabled or on a
    // mature carry-forward row. Repeated runs share taskId, so this
    // disambiguates sibling rows and is carried in the per-task link (?r=NN) so
    // each replicate opens its own detail.
    replicateIndex: number | null;
    status: string | null;
    weightedScore: number | null;
    // True when nothing measured this row's variant (status.ts::unmeasuredVariants):
    // the row has no score and its variant has no pass rate.
    unmeasured: boolean;
    durationSeconds: number | null;
    // The agent's turns alone, without setup and grading. Optional so test
    // factories that predate it stay valid.
    agentSeconds?: number | null;
    // Time spent checking success criteria (run.json `grading_ms`). Null when
    // not measured or on a run.json that predates the key — never 0.
    gradingSeconds?: number | null;
    totalCostUsd: number | null;
    actualCommands: number | null;
    totalTurns: number | null;
    expectedTurns: number | null;
    // Wall clock this task is expected to need, derived per harness from run
    // history and stamped into run.json by the eval runner. Null = unscored
    // (too little history, or a run predating the stamp) — never "on target".
    // Runs alongside expectedTurns while the turn budget is still reported.
    expectedSeconds: number | null;
    // True when the agent's final iteration emitted a text reply
    // (i.e. ResultMessage.result was non-empty). Lets grid/trends
    // Turns cells inflate by +1 on a row that lacks total_turns.
    hasFinalReply: boolean;
    // Per-task token totals from run.json. Null on a row that records
    // none (a mature carry-forward row). `inputTokens` is the disjoint
    // uncached slice (run.json `input_tokens` is serialized from
    // TokenUsage.uncached_input_tokens — see run_record.py), so it
    // sits alongside the cache columns without overlap.
    inputTokens: number | null;
    outputTokens: number | null;
    cacheCreationTokens: number | null;
    cacheReadTokens: number | null;
    // Model the task ran on (run.json `model_used`). Used to price token
    // buckets as USD for the Tokens↔USD column toggle. Null on a mature
    // carry-forward row.
    model: string | null;
    tags: string[];
    // Derived primary group. See deriveSkill below for the resolution chain.
    skill: string | null;
    // True when this row is a "mature" task the nightly skipped this run and
    // carried forward as a pass (run.json `mature_skipped`). The task wasn't
    // executed, so it has no per-task detail to link to. False on normal rows.
    matureSkipped: boolean;
}

export interface CriterionResult {
    criterionType: string | null;
    description: string | null;
    score: number | null;
    details: string | null;
    error: string | null;
    evaluationStatus: "evaluated" | "not_evaluated";
    // Mirrors the Python CriterionResult fields. `gating: false` (weight: 0) means
    // the criterion is informational — measured, but excluded from the score and
    // the pass/fail gate, so it must not render as PASS/FAIL.
    passThreshold: number;
    gating: boolean;
}

interface RawCriterionResult {
    criterion_type?: string;
    description?: string;
    score?: number;
    details?: string;
    error?: string | null;
    evaluation_status?: "evaluated" | "not_evaluated";
    pass_threshold?: number;
    gating?: boolean;
}

export function parseCriterionResults(
    criteria: RawCriterionResult[] | undefined,
): CriterionResult[] {
    return (criteria ?? []).map((criterion) => ({
        criterionType: criterion.criterion_type ?? null,
        description: criterion.description ?? null,
        score: criterion.score ?? null,
        details: criterion.details ?? null,
        error: criterion.error ?? null,
        evaluationStatus: criterion.evaluation_status ?? "evaluated",
        passThreshold: criterion.pass_threshold ?? 0.9,
        gating: criterion.gating ?? true,
    }));
}

export interface ElementExecution {
    elementId: string;
    elementType: string | null;
    status: string;
    startedAt: string | null;
    completedAt: string | null;
    errorMessage: string | null;
    outputPreview: string | null;
}

export interface FlowDebugResult {
    finalStatus: string | null;
    studioWebUrl: string | null;
    jobKey: string | null;
    elements: ElementExecution[];
}

export interface ToolCall {
    index: number;
    tool: string;
    summary: string;
}

// One assistant message in the SDK transcript. Captured per `iterations[i].
// messages[j]` and used by the message-timeline view. Includes:
//   - timing: generation_duration_ms, and any captured tool executions that
//     this message kicked off (matched by tool_use_id).
//   - content: a flattened list of typed blocks (thinking / tool_use / text).
export interface MessageEvent {
    index: number;                // 1-based order across the whole task
    // "assistant" = a real LLM generation. "reconciliation" = the synthetic
    // terminal entry (one per turn) carrying tokens the agent billed but never
    // surfaced as a generation — so summing the four token buckets across the
    // stream reproduces the authoritative turn total. user/system live in
    // iteration metadata, not here.
    role: "assistant" | "reconciliation";
    startedAt: string | null;
    completedAt: string | null;
    generationMs: number | null;  // LLM generation time for this message
    thinkingMs: number | null;    // portion of generationMs attributable to thinking blocks
    textMs: number | null;        // portion of generationMs attributable to text blocks
    toolGenMs: number | null;     // portion of generationMs attributable to tool_use blocks
    // Generation time in an emission that mixed block kinds but carried no
    // apportionable content, so it belongs to no kind. Null when everything
    // was attributable — which is every single-kind (claude-code) emission.
    // Rendered as "unsplit" (the MIXED badge already means something else).
    //
    // thinkingMs + textMs + toolGenMs + mixedGenMs === generationMs, always.
    //
    // The OUTPUT side has no such bucket, so its sibling invariant —
    // thinkingOutputTokens + textOutputTokens + Σ toolUses[].outputTokens
    // === outputTokens — holds for every emission EXCEPT one with no
    // sizeable content, whose output is attributed to no kind. It can only
    // under-sum, never over: over-summing was the double-count this replaced.
    mixedGenMs: number | null;
    blockTypes: ("thinking" | "tool_use" | "text")[];
    thinkingText: string | null;  // concatenated thinking blocks
    text: string | null;          // concatenated text blocks (final reply chunks)
    toolUses: MessageToolUse[];   // resolved against iteration.commands by tool_use_id
    // Per-message token usage from the Anthropic API. Summed across grouped
    // raws (one logical emission may span multiple MessageEntry rows when
    // the CLI splits content blocks). null when no raw in the group carried
    // a usage figure.
    inputTokens: number | null;
    outputTokens: number | null;
    cacheWriteTokens: number | null;
    cacheReadTokens: number | null;
    // Branch identity for the prompt-cache cascade tree: the Task tool_use_id
    // that spawned this message's sub-agent, null for the main thread. Calls
    // grouped by this value form a branch whose context is re-read only within
    // itself — a sub-agent's tokens don't cascade into the main thread or siblings.
    parentToolUseId: string | null;
    // Anthropic's `reasoning_tokens`. ~Always 0 from the SDK, so it is NOT
    // used to attribute thinking output — see thinkingOutputTokens. Kept for
    // completeness. null when no raw in the group recorded it.
    reasoningTokens: number | null;
    // Output tokens attributed to the thinking block(s), taken from the real
    // per-emission output_tokens of the thinking emission (the agent splits a
    // call's output across its blocks by content length). null when no output
    // was recorded or the group has no thinking block.
    thinkingOutputTokens: number | null;
    // Output tokens attributed to the text block(s) — the text emission's own
    // recorded output_tokens. Null when there's no output figure or no text block.
    textOutputTokens: number | null;
    // Model id on the emission (e.g. "claude-sonnet-4-6"). Consumed by the
    // cascade-aware thinking-cost simulator to price each message. null when
    // no raw in the group recorded it.
    model: string | null;
    // Rate-card ESTIMATE of this message's cost in USD, priced from the
    // per-message token buckets and model against the shared rate table
    // (lib/pricing.ts). The SDK only reports a cumulative per-turn cost, so this
    // is the rate-accurate per-message attribution. Actual per-call cost (LiteLLM
    // backend) is NOT distributed here — it lives in the separate providerCalls
    // per-call table. null when the model is unpriced or no token figure was
    // recorded.
    costUsd: number | null;
    // Only set on a `reconciliation` row: the human-readable explanation of why
    // these tokens are unattributed (e.g. fixed prompt overhead + sub-agent
    // input the stream doesn't bubble up). null on assistant rows.
    note: string | null;
}

export interface MessageToolUse {
    toolName: string;
    toolUseId: string | null;
    // Human-friendly summary (description-first). Kept for compatibility with
    // anything that already consumes the old single-string display.
    summary: string;
    // The actual operative argument the agent passed: shell command for Bash,
    // file_path for Read/Write/Edit, skill id for Skill, pattern for Grep, etc.
    // This is what you'd run to reproduce the call. Null only when no
    // recognizable key was present.
    argText: string | null;
    // The optional `description` field on the tool call — agent's stated intent.
    // Only set when distinct from argText and present in the params.
    description: string | null;
    genMs: number | null;         // LLM generation time for this tool_use block
    durationMs: number | null;    // tool execution time (separate from generationMs)
    // The same execution as epoch milliseconds, so overlapping calls can be
    // UNIONED rather than summed. `durationMs` alone cannot do that: two
    // concurrent 5s calls sum to 10s of wall clock that only took 5, and a
    // residual computed against the sum goes negative for a healthy run.
    // Null on a call the harness never timed or never bounded (the retired
    // `delegate-sdk` adapter recorded only `durationMs`).
    execStartMs: number | null;
    execEndMs: number | null;
    isError: boolean;
    resultPreview: string | null; // short truncated preview of the result
    // Output tokens for this tool_use — the tool emission's recorded
    // output_tokens (the agent records output per block-emission). Only when a
    // single emission carries multiple parallel tool_uses is it split among
    // them (by arg-size proxy). null when no output_tokens was recorded.
    outputTokens: number | null;
    // Approx token size of THIS tool's result content (measured from the
    // untruncated result, cache-independent). Drives the cost simulator's
    // tool-output lever — works whether or not prompt caching was enabled.
    resultTokens: number | null;
}

export interface ArtifactRef {
    relPath: string;
    // Lowercased file extension without the dot ("flow", "md", "json"), or
    // "file" when the name has no extension. Drives the KindChip label/color.
    kind: string;
    sizeBytes: number;
}

export interface TaskDetail extends TaskResultSummary {
    runId: string;
    // Component/tool versions parsed from THIS task's own task.json
    // environment_info (cli + @uipath/*-tool plugins) — the versions that
    // actually ran for this task, which can diverge from the run-level
    // aggregate when tool resolution drifts mid-run (a task that invokes
    // `uip <tool>` can pull a different alpha than its siblings).
    componentShas: ComponentSha[];
    finalStatus: string | null;
    errorMessage: string | null;
    taskDescription: string | null;
    criteria: CriterionResult[];
    postFailureCriteria: CriterionResult[];
    artifacts: ArtifactRef[];
    flowDebug: FlowDebugResult | null;
    toolCalls: ToolCall[];
    // Final text-only assistant message (no tool call) — sourced from the
    // last turn's ResultMessage.result. Renders as the trailing entry in
    // the Turn timeline so the (5) header reconciles with the 4 tool calls.
    finalAssistantText: string | null;
    // Per-assistant-message timeline data. Empty when the task produced no
    // messages; the message-timeline section then doesn't render.
    messages: MessageEvent[];
    // Per-task token totals summed across iterations.
    tokens: TokenTotals;
    // Per-sub-agent token breakdown, derived by grouping the parsed messages on
    // `parentToolUseId` (the spawning Agent call's tool_use_id). Each sub-agent's
    // generations are tagged with that id — Codex's child generations are
    // reconstructed from its rollout, and Claude's terminal generation is
    // synthesized as one too — so the breakdown is complete and keyed by the
    // spawning tool_use_id (the message timeline can therefore join it back to
    // the Agent row). The cost simulator consumes the values via Object.values().
    // Empty for runs/turns with no spawned sub-agents.
    subAgentUsageByToolId: Record<string, SubAgentTotals>;
    // The task's harness head and tail, summed over its turns. `null` when no
    // turn measured that end — never 0, which would claim the harness started
    // or finished instantly. Subtracted from the timeline's Unaccounted cell so
    // that residual is what is left after every named bucket.
    harnessStartupMs: number | null;
    harnessTeardownMs: number | null;
    // The task's tool bucket as the HARNESS recorded it: the sum of its turns'
    // `tool_union_ms`. `null` on a run predating the field, which is what makes
    // the task page fall back to computing the union from the messages — the
    // two agree by construction, since `toolExecutionMs` applies the same
    // bounded-spans-only policy as `timing.main_thread_tool_spans`.
    storedToolMs: number | null;
    // TASK-scoped phases either side of the agent's turns, so the timeline's
    // Unaccounted cell is a residual rather than a name for the setup phase.
    // `setupMs` is sandbox provisioning + agent start() + pre_run; `gradingMs`
    // is every success-criteria check the row made. Both `null` when the run
    // predates the fields or (for grading) when nothing was graded — never 0,
    // which would claim the phase ran instantly.
    setupMs: number | null;
    gradingMs: number | null;
    // Per-call ACTUAL cost + cache audit rows, grouped by turn iteration. Only
    // turns whose `provider_call_costs` list is non-empty appear (LiteLLM/
    // open-weight backend; empty on Claude/Bedrock). Rendered as a standalone
    // per-call table, NOT distributed onto individual transcript messages.
    providerCalls: { iteration: number; calls: ProviderCallEntry[] }[];
}

// One per-call audit row from `TurnRecord.provider_call_costs` — the actual
// cost + cache split the LiteLLM proxy captured for a single upstream call
// (open-weight backend). The turn-level total_cost_usd remains the real bill;
// these rows are an itemized breakdown surfaced as a separate table. Empty list
// on non-LiteLLM backends.
export interface ProviderCallEntry {
    callId: string | null;
    costUsd: number | null;
    inputTokens: number | null;
    cacheReadTokens: number | null;
    cacheWriteTokens: number | null;
    outputTokens: number | null;
}

// Full per-sub-agent token breakdown (all components, cache-read included).
export interface SubAgentTotals {
    total: number;
    input: number;
    output: number;
    cacheCreation: number;
    cacheRead: number;
}

// Sum one optional per-turn measurement across a task's turns. `null` — never
// 0 — when no turn carried the value, because 0 means "measured, and instant"
// while null means nobody measured (the `TurnRecord` fields' own contract, and
// what CE058 guards on the Python side). Non-finite values are dropped rather
// than poisoning the total with NaN.
function sumMeasured(values: (number | null | undefined)[]): number | null {
    let total: number | null = null;
    for (const v of values) {
        if (typeof v !== "number" || !Number.isFinite(v)) continue;
        total = (total ?? 0) + v;
    }
    return total;
}

// Three of the task's four wall-clock buckets, summed over its turns. The
// per-turn values are measured by `coder_eval/timing.py` — head and tail by
// `decompose_turn`, the tool union at the collector seam — and the summation is
// evalboard-only, a hand-written mirror of `result_metrics.turn_time_buckets`
// (unlike the rate table, which is generated). The arithmetic that consumes it, the
// Unaccounted residual in `_sections.tsx`, is the deliberate second
// implementation `decompose_turn`'s docstring names.
//
// GENERATION is deliberately not here and has no stored twin on either side:
// it is a one-line sum over the message stream, and the reconciliation entry
// exists precisely so a consumer sums that stream rather than reading a
// separate aggregate. `toolMs` is the opposite case — union arithmetic plus a
// sub-agent filter — which is why it earns storage.
//
// `toolMs` is null when NO turn carries the field, which is every run recorded
// before it existed; the caller then computes it from the messages instead.
export function sumTurnBuckets(turns: TurnEntry[]): {
    startupMs: number | null;
    teardownMs: number | null;
    toolMs: number | null;
} {
    return {
        startupMs: sumMeasured(turns.map((t) => t.harness_startup_ms)),
        teardownMs: sumMeasured(turns.map((t) => t.harness_teardown_ms)),
        toolMs: sumMeasured(turns.map((t) => t.tool_union_ms)),
    };
}

// Group the parsed assistant messages by `parentToolUseId` into a per-sub-agent
// token breakdown. A sub-agent's generations all carry the spawning Agent call's
// tool_use_id; main-thread messages (parentToolUseId null/undefined) are skipped.
// Keyed by that tool_use_id so the timeline can join it to the Agent row, with
// the values flowing to the cost simulator via Object.values(). Empty when no
// message is parented to a sub-agent spawn.
export function aggregateSubAgentUsage(
    messages: MessageEvent[],
): Record<string, SubAgentTotals> {
    const out: Record<string, SubAgentTotals> = {};
    for (const m of messages) {
        if (m.role === "reconciliation") continue; // not a sub-agent generation
        const toolId = m.parentToolUseId;
        if (!toolId) continue;
        const input = m.inputTokens ?? 0;
        const output = m.outputTokens ?? 0;
        const cacheCreation = m.cacheWriteTokens ?? 0;
        const cacheRead = m.cacheReadTokens ?? 0;
        const prev = out[toolId];
        out[toolId] = {
            input: (prev?.input ?? 0) + input,
            output: (prev?.output ?? 0) + output,
            cacheCreation: (prev?.cacheCreation ?? 0) + cacheCreation,
            cacheRead: (prev?.cacheRead ?? 0) + cacheRead,
            total: (prev?.total ?? 0) + input + output + cacheCreation + cacheRead,
        };
    }
    return out;
}

// ---------- run.json schema ----------

// Exported so a test can type its fixtures against deriveRunDuration's
// published signature rather than restating the row shape.
export interface RawTaskResult {
    task_id?: string;
    // Experiment arm that produced this row (the <variant> sub-dir). Written by
    // run_record.py on every executed row; absent on a mature carry-forward row,
    // which reads as DEFAULT_VARIANT_ID.
    variant_id?: string | null;
    // Replicate index of this row (the <variant>/<task>/<NN> sub-dir). Repeated
    // runs of one task share a task_id; this is what tells the rows apart. Null
    // when repeats are disabled.
    replicate_index?: number | null;
    status?: string;
    // The bridge writes 0.0 for a crash, a timeout or a budget stop, also when
    // nobody graded it.
    weighted_score?: number | null;
    // Whether the replicate has a grade. Absent on a run.json that 0.12 wrote,
    // where a null weighted_score says that there is none.
    has_grade?: boolean;
    // END-TO-END seconds: setup + the agent's turns + grading.
    duration?: number;
    iterations?: { duration_seconds?: number | null }[] | null;
    // The split of `duration` (#212). Absent on run.json written before it;
    // null = not measured (grading_ms is null on an ungraded or detached grade).
    agent_wall_ms?: number | null;
    setup_ms?: number | null;
    grading_ms?: number | null;
    // The whole bill: agent + checks + simulator.
    total_cost_usd?: number | null;
    // The subject agent's spend alone. Absent on run.json written before the
    // split; null = unpriced.
    agent_cost_usd?: number | null;
    // False when any part of the row's cost is a lower bound (a timeout, or
    // tokens the rate card could not price).
    cost_complete?: boolean;
    input_tokens?: number | null;
    output_tokens?: number | null;
    cache_creation_input_tokens?: number | null;
    cache_read_input_tokens?: number | null;
    actual_commands?: number;
    // Cumulative SDK turn count + configured target. Absent on runs from
    // before the dashboard-expected-turns PR; both fields are optional and
    // null-fallback through the cell helpers in lib/turns.ts.
    total_turns?: number;
    expected_turns?: number | null;
    // Derived expected wall clock for this task, stamped by the eval runner
    // (see eval_runner/skills/timing.py). Absent on unscored tasks and on every
    // run predating the stamp, which read as unscored through lib/timing.ts.
    expected_seconds?: number | null;
    // Documented visible-turn count (tool calls + final reply) — the canonical
    // metric the "within expected turns" chart compares against expected_turns.
    // Absent on a salvaged run.json (eval_runner `salvage-run`);
    // visibleTurnsFromRaw() then reconstructs it from actual_commands +
    // has_final_reply (the identical formula).
    visible_turns?: number | null;
    // True iff the final iteration's ResultMessage.result was non-empty.
    // Absent on a salvaged run.json — treated as false.
    has_final_reply?: boolean;
    tags?: string[];
    // Source YAML path.
    task_path?: string | null;
    // Model the task ran on (e.g. "claude-sonnet-4-6"). Used to price token
    // buckets as USD.
    model_used?: string | null;
    // Per-task agent config; `type` is the harness (coder-eval AgentKind, e.g.
    // "claude-code" | "codex" | "antigravity"). Used to derive the run's harness
    // when the run-level RunConfig stamp is absent (a direct coder-eval run).
    agent_config?: { type?: string | null } | null;
    // Activation enrichment the dashboard folds onto each case row in the nested
    // activation run.json (see cli.py _finalize_activation_run). Absent on skills
    // rows. `prompt` = the case's prompt text; `expected_skill` = the skill the
    // prompt targets ("" for a negative case); `triggered_skill` = the skill that
    // actually fired ("" = none fired). A mismatch between the two is a mistake.
    prompt?: string | null;
    expected_skill?: string | null;
    triggered_skill?: string | null;
    // Set by the nightly runner (eval_runner) on a carried-forward row for a
    // "mature" task it skipped this run. Absent on normal rows.
    mature_skipped?: boolean;
}

interface RawRunJson {
    run_id?: string;
    start_time?: string;
    end_time?: string;
    total_duration_seconds?: number;
    tasks_run?: number;
    tasks_succeeded?: number;
    tasks_failed?: number;
    tasks_error?: number;
    // Rows that ran but were never scored (`coder-eval execute`). Optional: a
    // run.json written before the field existed simply has none.
    tasks_not_graded?: number;
    // Serialized computed field (SuiteRollup/RunSummary expose their
    // denominator so consumers stop re-deriving it). Optional: run.json files
    // written before it existed carry only the buckets.
    tasks_graded?: number;
    task_results?: RawTaskResult[];
    // Values are scalars except `tool_plugins`, a {plugin: version} map of
    // the installed @uipath/*-tool packages (recorded since coder_eval #366).
    environment_info?: Record<
        string,
        string | number | null | Record<string, string>
    >;
    // Per-skill activation rollup. Present ONLY on the nested activation sub-run's
    // run.json (run_id/activation/run.json), which the dashboard finalizes with
    // compute_activation_rollup. The top-level skills run.json never carries it.
    activation?: RawActivation;
    // Run-level wall-clock rollup stamped by the eval runner alongside the
    // per-task expected_seconds. Absent on runs predating it.
    timing?: RawTiming;
}

// The `timing` block from run.json. `tolerance` is recorded by the runner so the
// dashboard can never disagree with the run it is describing about what counted
// as "within expected".
interface RawTiming {
    harness?: string;
    pool_runs?: number;
    time_per_passed_task?: number | null;
    scored_tasks?: number;
    unscored_tasks?: number;
    within_expected_time?: number;
    within_expected_rate?: number | null;
    tolerance?: number;
}

interface RawActivation {
    score?: number;
    denominator?: number;
    min_prompts?: number;
    n_skills_sampled?: number;
    n_cases?: number | null;
    per_skill?: {
        skill?: string;
        recall_yes?: number | null;
        n_prompts?: number;
        sampled?: boolean;
        contributes?: number;
    }[];
}

export interface ActivationSkillScore {
    skill: string;
    recallYes: number | null;
    nPrompts: number;
    sampled: boolean; // ran a full sample (>= minPrompts positive prompts)
    contributes: number; // recallYes when sampled, else 0
}

// Activation rollup from the nested activation run.json["activation"].
// score = mean over the FULL skill catalog of recall.yes, where a skill counts 0
// unless it ran >= minPrompts positive prompts — so coverage gaps drag it down.
export interface ActivationScore {
    score: number;
    denominator: number;
    minPrompts: number;
    nSkillsSampled: number;
    nCases: number | null;
    perSkill: ActivationSkillScore[];
}

// One activation case for the /runs/<id>/activation cases table. Read from the
// nested activation run.json's task_results, enriched dashboard-side.
export interface ActivationCaseRow {
    taskId: string;
    // The prompt text the agent received; null on rows the enrichment couldn't
    // resolve (e.g. re-merged old run with no per-case task.json).
    prompt: string | null;
    // The skill the prompt targets; null for a negative case (nothing should fire).
    expectedSkill: string | null;
    // The skill that actually fired; "" = none fired, null = unknown (no signal).
    // A mismatch with expectedSkill is a mistake (miss / false positive / wrong skill).
    triggeredSkill: string | null;
}

function mapActivation(
    a: RawActivation | undefined | null,
): ActivationScore | null {
    if (!a || typeof a.score !== "number") return null;
    return {
        score: a.score,
        denominator: a.denominator ?? 0,
        minPrompts: a.min_prompts ?? 20,
        nSkillsSampled: a.n_skills_sampled ?? 0,
        nCases: a.n_cases ?? null,
        perSkill: (a.per_skill ?? []).map((p) => ({
            skill: p.skill ?? "",
            recallYes: p.recall_yes ?? null,
            nPrompts: p.n_prompts ?? 0,
            sampled: p.sampled ?? false,
            contributes: p.contributes ?? 0,
        })),
    };
}

// Components captured in run env_info, one key each. `nonShaUrl` is the link
// target used when the env value isn't a SHA (e.g. an npm package version) —
// null means no link.
const COMPONENTS: {
    display: string;
    repo: string | null;
    nonShaUrl: string | null;
    // Link target for a semver-shaped value, given the value itself. Takes
    // precedence over `nonShaUrl` when it returns a URL. This is how a released
    // component links at its own version rather than at a moving list page.
    versionUrl?: (version: string) => string | null;
    key: string;
}[] = [
    {
        display: "coder_eval",
        repo: "UiPath/coder_eval",
        nonShaUrl: null,
        // The released package version (e.g. "0.12.14"), which is what the
        // suite pins. The Release workflow tags `v<version>`.
        versionUrl: (v) => `https://github.com/UiPath/coder_eval/releases/tag/v${v}`,
        key: "coder_eval",
    },
    {
        display: "skills",
        repo: "UiPath/skills",
        nonShaUrl: null,
        key: "skills_git_commit",
    },
    {
        display: "cli",
        repo: "UiPath/cli",
        nonShaUrl: "https://github.com/UiPath/cli/pkgs/npm/cli/versions",
        key: "cli_version",
    },
];

export function extractComponentShas(
    env: RawRunJson["environment_info"],
): ComponentSha[] {
    if (!env) return [];
    const out: ComponentSha[] = [];
    for (const comp of COMPONENTS) {
        const value = env[comp.key];
        // Skip "unknown": what env_info records for a value it could not
        // resolve (in-container there is no repo checkout to `git rev-parse`).
        if (typeof value !== "string" || !value || value.toLowerCase() === "unknown") {
            continue;
        }
        let url: string | null = null;
        if (comp.repo && SHA_RE.test(value)) {
            url = `https://github.com/${comp.repo}/tree/${value}`;
        } else {
            // Not SHA-shaped, so it's a version label. Prefer an exact
            // per-version link; fall back to the component's list page.
            url = comp.versionUrl?.(value) ?? comp.nonShaUrl;
        }
        out.push({ name: comp.display, sha: value, url });
    }
    // Tool plugins (e.g. maestro-tool) version independently of the cli
    // shell, and the plugin's bundled schema — not the shell version — often
    // decides behavior; surface each one as its own chip after `cli`.
    // Published from the same GitHub Packages feed as @uipath/cli.
    const plugins = env.tool_plugins;
    if (plugins != null && typeof plugins === "object") {
        for (const [name, version] of Object.entries(plugins).sort(([a], [b]) =>
            a.localeCompare(b),
        )) {
            if (typeof version !== "string" || !version) continue;
            out.push({
                name,
                sha: version,
                url: `https://github.com/UiPath/cli/pkgs/npm/${encodeURIComponent(name)}/versions`,
            });
        }
    }
    return out;
}

// ---------- Readers ----------

export async function listRunIds(
    source: Source = DEFAULT_SOURCE,
): Promise<string[]> {
    // Local mode resolves here rather than inside blob.ts because RUNS_DIR — and
    // therefore the per-source root — lives in this module. Listing off the bare
    // LOCAL_RUNS_DIR would return the DEFAULT source's ids for every source,
    // while every read below resolves under runsDirFor(RUNS_DIR, source): the
    // listing and the reads would disagree about which container they describe.
    if (LOCAL_RUNS_DIR) return listRunIdsLocal(runsDirFor(RUNS_DIR, source));
    return listRunIdsRemote(source.container);
}

export async function latestRunId(
    source: Source = DEFAULT_SOURCE,
): Promise<string | null> {
    const ids = await listRunIds(source);
    return ids[0] ?? null;
}

async function readJson<T>(p: string): Promise<T | null> {
    try {
        const raw = await fs.readFile(p, "utf-8");
        return JSON.parse(raw) as T;
    } catch {
        return null;
    }
}

// Request-scoped memo. A run.json is 1.5-6.5 MB and the run page reads the same
// one twice (readRunSummary and readRunTasks); `dedupe` in blob.ts collapses only
// the download, not the read and parse. react/cache is per-request, so this
// never serves one request's data to another. The key is the argument tuple, so
// an omitted `source` and an explicit DEFAULT_SOURCE are two keys: one extra
// read at worst, never the wrong container.
const readRunJson = cache(
    async (
        id: string,
        source: Source = DEFAULT_SOURCE,
    ): Promise<RawRunJson | null> => {
        const dir = runsDirFor(RUNS_DIR, source);
        await ensureRunSummary(source.container, id, dir);
        return readJson<RawRunJson>(path.join(dir, id, "run.json"));
    },
);

// The activation suite is a nested sub-run: its self-contained run.json (enriched
// cases + the per-skill rollup) lives at <id>/activation/run.json, separate from
// the skills run.json so the latter stays exactly what coder-eval wrote. Null when
// the run has no activation suite.
async function readActivationRunJson(
    id: string,
    source: Source = DEFAULT_SOURCE,
): Promise<RawRunJson | null> {
    const dir = runsDirFor(RUNS_DIR, source);
    await ensureActivationSummary(source.container, id, dir);
    return readJson<RawRunJson>(path.join(dir, id, "activation", "run.json"));
}

// Activation cases run in the nested sub-run, so their per-case dirs (and row
// data) come from <id>/activation/... rather than the top-level run. coder-eval
// names the activation task "skill-activation", so its case task_ids are
// "skill-activation/<row>".
function isActivationTaskId(taskId: string): boolean {
    return taskId.startsWith("skill-activation/");
}

// Filesystem base for a task's content (before the optional `00` replicate dir):
// activation cases under <id>/activation/default/<taskId>, skills tasks under
// <id>/<variantId>/<taskId>.
//
// `variantId` is the experiment arm — coder_eval's path_utils.build_task_run_dir
// writes <run_dir>/<variant_id>/<task_id>/<NN>/ for every run, using "default"
// when the experiment declares no variants. Defaulting here therefore reproduces
// the old hardcoded path exactly for every single-arm run.
function taskContentBase(
    runId: string,
    taskId: string,
    variantId: string = DEFAULT_VARIANT_ID,
    source: Source = DEFAULT_SOURCE,
): string {
    const dir = runsDirFor(RUNS_DIR, source);
    // The activation sub-run is a nested single-variant run, so its cases always
    // sit under `default` regardless of the outer run's arms.
    return isActivationTaskId(taskId)
        ? path.join(dir, runId, "activation", DEFAULT_VARIANT_ID, taskId)
        : path.join(dir, runId, variantId, taskId);
}

// Resolve the skill (primary grouping axis) for a task. Two-stage fallback:
//   1. Parse "tasks/<skill>/..." from task_path — the folder a task lives
//      under in the skills repo is the authoritative skill name.
//   2. A task_path outside a tasks/<skill>/ folder: pick the first
//      skill-shaped tag. Convention in the skills repo: every task
//      lists its folder name as the first tag, and skill folders are
//      either "activation" or "uipath-*". The prefix check filters out
//      generic tags like "smoke"/"e2e" that may appear if a task is
//      missing the convention.
// Returns null when neither signal yields anything; the UI buckets these
// under an "unknown" group.
function deriveSkill(
    taskPath: string | null | undefined,
    tags: string[] | null | undefined,
): string | null {
    if (taskPath) {
        const m = taskPath.match(/(?:^|\/)tasks\/([^/]+)\//);
        if (m) return m[1];
    }
    for (const t of tags ?? []) {
        if (t === "activation" || t.startsWith("uipath-")) return t;
    }
    return null;
}

type TaskResultWithEvidence = RawTaskResult & { unmeasured: boolean };

function evidenceOf(t: RawTaskResult): EvidenceRow {
    return {
        variantId: t.variant_id,
        status: t.status ?? null,
        hasGrade: t.has_grade ?? t.weighted_score != null,
    };
}

// The `task_results` of one run.json, where a row of a variant that nothing measured
// has no score. Each reader of a row's score or rate takes its rows from here. Pass
// the whole run, not a subset: all its rows decide whether a variant was measured.
function withEvidence(raw: readonly RawTaskResult[]): TaskResultWithEvidence[] {
    const variants = unmeasuredVariants(raw.map(evidenceOf));
    return raw.map((t) =>
        variants.has(t.variant_id ?? DEFAULT_VARIANT_ID)
            ? { ...t, weighted_score: null, unmeasured: true }
            : { ...t, unmeasured: false },
    );
}

function toTaskRow(t: TaskResultWithEvidence): TaskResultSummary {
    const tags = t.tags ?? [];
    return {
        taskId: t.task_id ?? "",
        variantId: t.variant_id ?? null,
        replicateIndex: t.replicate_index ?? null,
        status: t.status ?? null,
        weightedScore: t.weighted_score ?? null,
        unmeasured: t.unmeasured,
        durationSeconds: t.duration ?? null,
        agentSeconds: agentSecondsFromRaw(t),
        gradingSeconds:
            typeof t.grading_ms === "number" ? t.grading_ms / 1000 : null,
        totalCostUsd: t.total_cost_usd ?? null,
        actualCommands: t.actual_commands ?? null,
        totalTurns: t.total_turns ?? null,
        expectedTurns: t.expected_turns ?? null,
        expectedSeconds: t.expected_seconds ?? null,
        hasFinalReply: t.has_final_reply ?? false,
        inputTokens: t.input_tokens ?? null,
        outputTokens: t.output_tokens ?? null,
        cacheCreationTokens: t.cache_creation_input_tokens ?? null,
        cacheReadTokens: t.cache_read_input_tokens ?? null,
        model: t.model_used ?? null,
        tags,
        skill: deriveSkill(t.task_path, tags),
        matureSkipped: t.mature_skipped ?? false,
    };
}

// Pass the whole run, as for withEvidence.
export function toTaskRows(raw: readonly RawTaskResult[]): TaskResultSummary[] {
    return withEvidence(raw).map(toTaskRow);
}

export interface RunDurationTotals {
    // Σ duration over EXECUTED rows, or the wall-clock fallback.
    seconds: number | null;
    // Rows that actually ran (mature-skipped excluded).
    executedTasks: number;
}

// Compute time for a run, and how many of its rows actually produced it.
//
// Mature-skipped rows leave BOTH sides: they are carried-forward passes that
// never executed, so counting their (absent or zero) duration alongside the
// rows that did work reports one number and describes another — a codex
// nightly rendered "1300 tasks · 15h 29m" for 397 tasks that ran. Mirrors
// overview.ts::timePerPassedTaskForTasks, which already excludes them.
//
// The sum is only trusted when EVERY executed row recorded a duration;
// otherwise the partial sum would understate the run drastically (1/50 rows
// with a duration would render as that single task's time), so it falls back
// to the run's wall clock.
export function deriveRunDuration(
    taskResults: RawTaskResult[],
    totalDurationSeconds: number | null | undefined,
): RunDurationTotals {
    const executed = taskResults.filter((t) => !t.mature_skipped);
    const allHaveDuration =
        executed.length > 0 && executed.every((t) => t.duration != null);
    return {
        seconds: allHaveDuration
            ? executed.reduce((a, t) => a + (t.duration ?? 0), 0)
            : (totalDurationSeconds ?? null),
        executedTasks: executed.length,
    };
}

export async function readRunSummary(
    id: string,
    source: Source = DEFAULT_SOURCE,
): Promise<RunSummary | null> {
    const data = await readRunJson(id, source);
    if (!data) return null;
    const taskResults = data.task_results ?? [];
    const totalCost = taskResults.reduce(
        (a, t) => a + (t.total_cost_usd ?? 0),
        0,
    );
    const duration = deriveRunDuration(
        taskResults,
        data.total_duration_seconds,
    );
    const models = tallyModels(taskResults);
    return {
        id,
        startTime: data.start_time ?? null,
        endTime: data.end_time ?? null,
        taskDurationSeconds: duration.seconds,
        tasksRun: data.tasks_run ?? taskResults.length,
        tasksExecuted: duration.executedTasks,
        tasksSucceeded: data.tasks_succeeded ?? 0,
        tasksFailed: data.tasks_failed ?? 0,
        tasksError: data.tasks_error ?? 0,
        tasksNotGraded: data.tasks_not_graded ?? 0,
        tasksGraded:
            data.tasks_graded ??
            (data.tasks_run ?? taskResults.length) - (data.tasks_not_graded ?? 0),
        totalCostUsd: taskResults.length ? totalCost : null,
        componentShas: extractComponentShas(data.environment_info),
        harness: extractRunConfig(data).harness,
        model: models.dominant,
        modelCount: models.distinct,
    };
}

// Dominant `model_used` across a run's rows, plus how many distinct models
// appeared. Mirrors mostCommonAgentType's "the thing these tasks ran on" vote,
// but also reports the spread so the run header can say when there was more than
// one instead of silently picking a winner.
//
// The vote groups on the NORMALIZED id (same key pricing resolves on) because
// the recorded string varies by code path: a row that errored before the model
// resolved keeps the qualified id it was configured with
// ("eu.anthropic.claude-sonnet-5") while completed rows record the bare one, so
// counting raw strings let one errored row read as a second model.
//
// Display stays the most common RAW string inside the winning group, so the chip
// shows what the run recorded rather than a derived value.
export function tallyModels(rows: RawTaskResult[]): {
    dominant: string | null;
    distinct: number;
} {
    const groups = new Map<string, Map<string, number>>();
    for (const r of rows) {
        const m = r.model_used;
        if (typeof m !== "string" || !m) continue;
        const key = normalizeModel(m);
        let raw = groups.get(key);
        if (!raw) {
            raw = new Map<string, number>();
            groups.set(key, raw);
        }
        raw.set(m, (raw.get(m) ?? 0) + 1);
    }
    let dominant: string | null = null;
    let bestN = 0;
    for (const raws of groups.values()) {
        let groupN = 0;
        let groupTop: string | null = null;
        let groupTopN = 0;
        for (const [model, n] of raws) {
            groupN += n;
            if (n > groupTopN) {
                groupTop = model;
                groupTopN = n;
            }
        }
        if (groupN > bestN) {
            dominant = groupTop;
            bestN = groupN;
        }
    }
    return { dominant, distinct: groups.size };
}

export async function readRunTasks(
    id: string,
    source: Source = DEFAULT_SOURCE,
): Promise<TaskResultSummary[] | null> {
    const data = await readRunJson(id, source);
    if (!data) return null;
    return toTaskRows(data.task_results ?? []).filter((t) => t.taskId);
}

// How many earlier runs to scan when resolving where a mature-skipped task last
// actually executed. A mature task is re-validated on a fixed 1-in-SLOT_COUNT
// slot (SLOT_COUNT = 5 in the runner's maturity.py), so its most recent real
// execution is at most ~5 *canonical* runs back; the headroom absorbs ad-hoc /
// smoke runs that listRunIds() interleaves but maturity replay ignores. The scan
// short-circuits once every task is resolved (at batch granularity), so this is
// a safety cap, not the typical read count.
const MATURE_SOURCE_LOOKBACK = 20;

// For each mature-skipped task in `fromRunId`, find the most recent *earlier* run
// whose row for that task actually executed (i.e. is not itself mature-skipped).
// Returns a map taskId → runId; a task with no executed run inside the look-back
// window is simply absent (the grid then renders it non-clickable, as before).
// Reads one run.json per scanned run, newest-first, stopping early once every
// task is resolved. `deps` is a test seam — production uses the real readers.
export async function findMatureSourceRuns(
    matureTaskIds: string[],
    fromRunId: string,
    deps?: {
        listIds?: () => Promise<string[]>;
        readRun?: (id: string) => Promise<RawRunJson | null>;
    },
    source: Source = DEFAULT_SOURCE,
): Promise<Record<string, string>> {
    const out: Record<string, string> = {};
    if (matureTaskIds.length === 0) return out;
    const listIds = deps?.listIds ?? (() => listRunIds(source));
    const readRun = deps?.readRun ?? ((id: string) => readRunJson(id, source));

    // listRunIds() is newest-first; scan strictly-older runs (those after the
    // source's index) so the first executed row we hit is the most recent one.
    const ids = await listIds();
    const start = ids.indexOf(fromRunId);
    if (start < 0) return out;

    const unresolved = new Set(matureTaskIds);
    const limit = Math.min(ids.length, start + 1 + MATURE_SOURCE_LOOKBACK);
    // Read in concurrent batches, then CONSUME each batch in index order so "the
    // most recent run that executed this task" is unchanged: the walk is still
    // newest-first, only the IO overlaps. Serially this was up to 20 round-trips
    // to Azure Files back-to-back before the page could render. Overshooting
    // costs at most BATCH-1 extra reads, and those are request-memoized.
    const BATCH = 5;
    for (let i = start + 1; i < limit && unresolved.size > 0; i += BATCH) {
        const batch = ids.slice(i, Math.min(i + BATCH, limit));
        const loaded = await Promise.all(batch.map((id) => readRun(id)));
        for (let j = 0; j < batch.length && unresolved.size > 0; j++) {
            for (const t of loaded[j]?.task_results ?? []) {
                const tid = t.task_id;
                if (!tid || !unresolved.has(tid) || t.mature_skipped) continue;
                out[tid] = batch[j];
                unresolved.delete(tid);
            }
        }
    }
    return out;
}

// Run-level activation rollup — read from the nested activation sub-run's
// run.json. Null when the run has no activation suite. Feeds the run-page card
// and the activation page's score header.
export async function readActivationScore(
    id: string,
    source: Source = DEFAULT_SOURCE,
): Promise<ActivationScore | null> {
    const data = await readActivationRunJson(id, source);
    return mapActivation(data?.activation);
}

// Activation cases — the per-case list for the /runs/<id>/activation page. Read
// from the nested activation run.json's task_results (separate from the skills
// run entirely). Returns the enriched case shape (prompt / skill / triggered)
// the dashboard bakes onto each row.
export async function readActivationTasks(
    id: string,
    source: Source = DEFAULT_SOURCE,
): Promise<ActivationCaseRow[] | null> {
    const data = await readActivationRunJson(id, source);
    if (!data) return null;
    return (data.task_results ?? [])
        .filter((t) => t.task_id)
        .map((t) => ({
            taskId: t.task_id ?? "",
            prompt: t.prompt ?? null,
            // Preserve "" (negative case → "none" expected) vs null (unknown /
            // un-enriched row → "—"). Same for triggeredSkill ("" = nothing fired).
            expectedSkill:
                typeof t.expected_skill === "string" ? t.expected_skill : null,
            triggeredSkill: t.triggered_skill ?? null,
        }));
}

// Minimal per-task / per-run projection used by the front-page overview
// (daily success chart + tag rails). Per-task detail is needed so that a
// tag filter can scope success rate to only matching tasks within a run.
export interface RunOverviewTask {
    taskId: string;
    status: string | null;
    tags: string[];
    skill: string | null;
    totalCostUsd: number | null;
    // The agent's spend alone: `totalCostUsd` minus checks and simulator.
    // Optional so test factories that predate it stay valid.
    agentCostUsd?: number | null;
    // False when the recorded cost is a lower bound. Undefined === complete.
    costComplete?: boolean;
    durationSeconds: number | null;
    // The agent's turns alone: `durationSeconds` minus sandbox setup, pre_run,
    // grading and cleanup. Optional so test factories that predate it stay valid.
    agentSeconds?: number | null;
    weightedScore: number | null;
    // True when nothing measured this row's variant, or the whole run: a reader of
    // these rows pools the arms, as the `pass_rate` of run.json does. Only the
    // rows of a variant that nothing measured lose their score.
    unmeasured: boolean;
    actualCommands: number | null;
    totalTurns: number | null;
    expectedTurns: number | null;
    expectedSeconds: number | null;
    visibleTurns: number | null;
    hasFinalReply: boolean;
    // True when the nightly skipped this mature task and carried it forward as a
    // pass (run.json `mature_skipped`). It still counts as a SUCCESS outcome,
    // but it wasn't executed — so its 0-cost/0-duration row must be excluded
    // from per-task averages (see lib/trends.ts) rather than dragging them down.
    // Optional so test factories that predate the field stay valid (undefined
    // === a normal executed row).
    matureSkipped?: boolean;
}

export interface RunOverview {
    id: string;
    tasks: RunOverviewTask[];
    // Whole-run aggregates (mirrors readRunSummary). Carried here so the
    // front-page table and the chart can be built from a single read.
    totalCostUsd: number | null;
    taskDurationSeconds: number | null;
    // Rows that actually executed (mature-skipped excluded) — the set
    // taskDurationSeconds is summed over, so the two always describe the same
    // rows. Optional only so test factories predating it stay valid; a reader
    // with no value falls back to the full task count, which is what every
    // pre-mature_skipped run means anyway.
    tasksExecuted?: number;
    componentShas: ComponentSha[];
    // Run-level harness (coder-eval AgentKind) from the RunConfig stamp
    // (environment_info.run_config), falling back to the most common per-task
    // agent_config.type. `environment` (alpha/prod) is captured but intentionally
    // NOT surfaced in the UI yet. Both optional so test factories predating them stay valid.
    harness?: string | null;
    environment?: string | null;
    // run.json `start_time` (ISO wall-clock). Pipeline runs derive their date
    // from the date-shaped id; ad-hoc ids carry no date, so the ad-hoc listing
    // orders by this instead. Optional so test factories predating it stay valid.
    startedAt?: string | null;
    // Seconds of every task that ran, over the number that passed — the headline
    // efficiency number, as stamped by the runner. Failures are in the numerator
    // on purpose: a run that spends an hour failing is a worse run. Null when the
    // run predates stamping (the front page then falls back to the task rows).
    timePerPassedTask?: number | null;
}

// Visible-turn count for a task row: the persisted `visible_turns` field when
// present, else reconstructed as actual_commands + (1 if final reply). That
// reconstruction is the documented turn rule (tool calls + final reply) and is
// provably identical to the persisted field — so it backfills the "within
// expected turns" metric for a salvaged run.json. null when neither signal is
// present.
export function visibleTurnsFromRaw(t: {
    visible_turns?: number | null;
    actual_commands?: number | null;
    has_final_reply?: boolean;
}): number | null {
    if (t.visible_turns != null) return t.visible_turns;
    if (t.actual_commands != null) {
        return t.actual_commands + (t.has_final_reply ? 1 : 0);
    }
    return null;
}

// The run's harness + environment. Prefers the run-level RunConfig stamped by
// eval_runner into environment_info.run_config; falls back to the most common
// per-task agent_config.type (a direct coder-eval run carries no stamp).
// Returns null harness when no row names one (nothing executed).
export function extractRunConfig(data: RawRunJson): {
    harness: string | null;
    environment: string | null;
} {
    const rc = data.environment_info?.run_config;
    if (rc && typeof rc === "object" && !Array.isArray(rc)) {
        const r = rc as Record<string, unknown>;
        return {
            // A present-but-partial stamp (run_config object with no/empty
            // harness) falls back to the per-task agent_config vote rather
            // than nulling out — otherwise a real codex/antigravity run is
            // mislabeled as the claude-code default.
            harness:
                typeof r.harness === "string" && r.harness
                    ? r.harness
                    : mostCommonAgentType(data.task_results ?? []),
            environment:
                typeof r.environment === "string" ? r.environment : null,
        };
    }
    return {
        harness: mostCommonAgentType(data.task_results ?? []),
        environment: null,
    };
}

// Most frequent per-task agent_config.type across a run's rows, or null if none
// declare one. A run is single-harness in practice, so this is just a robust
// "the harness these tasks ran on" for runs without the run-level stamp.
function mostCommonAgentType(rows: RawTaskResult[]): string | null {
    const counts = new Map<string, number>();
    for (const r of rows) {
        const t = r.agent_config?.type;
        if (typeof t === "string" && t)
            counts.set(t, (counts.get(t) ?? 0) + 1);
    }
    let best: string | null = null;
    let bestN = 0;
    for (const [t, n] of counts) {
        if (n > bestN) {
            best = t;
            bestN = n;
        }
    }
    return best;
}

// Prefers the row's stored `agent_wall_ms` (written by the runner's
// result_metrics.agent_wall_ms with this same rule), so the board and run.md
// agree by construction. The iterations sum is the legacy path for a run.json
// written before the key existed. A stored null stays null.
export function agentSecondsFromRaw(t: RawTaskResult): number | null {
    if (t.agent_wall_ms !== undefined) {
        return typeof t.agent_wall_ms === "number" ? t.agent_wall_ms / 1000 : null;
    }
    const seconds = (t.iterations ?? [])
        .map((i) => i.duration_seconds)
        .filter((d): d is number => typeof d === "number" && d > 0);
    return seconds.length ? seconds.reduce((a, d) => a + d, 0) : null;
}

// The figure that compares harnesses: check spend belongs to the suite's
// criteria. A run.json written before the split has only the whole bill, so that
// is its fallback. A stored null stays null: unpriced, not free.
export function agentCostFromRaw(t: RawTaskResult): number | null {
    if (t.agent_cost_usd !== undefined) return t.agent_cost_usd;
    return t.total_cost_usd ?? null;
}

export async function readRunOverview(
    id: string,
    source: Source = DEFAULT_SOURCE,
): Promise<RunOverview | null> {
    const data = await readRunJson(id, source);
    if (!data) return null;
    const taskResults = data.task_results ?? [];
    const runUnmeasured = nothingMeasured(taskResults.map(evidenceOf));
    const tasks: RunOverviewTask[] = withEvidence(taskResults)
        .filter((t) => t.task_id)
        .map((t) => {
            const tags = t.tags ?? [];
            return {
                taskId: t.task_id ?? "",
                status: t.status ?? null,
                tags,
                skill: deriveSkill(t.task_path, tags),
                totalCostUsd: t.total_cost_usd ?? null,
                agentCostUsd: agentCostFromRaw(t),
                costComplete: t.cost_complete ?? true,
                durationSeconds: t.duration ?? null,
                agentSeconds: agentSecondsFromRaw(t),
                weightedScore: t.weighted_score ?? null,
                unmeasured: runUnmeasured || t.unmeasured,
                actualCommands: t.actual_commands ?? null,
                totalTurns: t.total_turns ?? null,
                expectedTurns: t.expected_turns ?? null,
                expectedSeconds: t.expected_seconds ?? null,
                visibleTurns: visibleTurnsFromRaw(t),
                hasFinalReply: t.has_final_reply ?? false,
                matureSkipped: t.mature_skipped ?? false,
            };
        });
    const totalCost = taskResults.reduce(
        (a, t) => a + (t.total_cost_usd ?? 0),
        0,
    );
    const duration = deriveRunDuration(
        taskResults,
        data.total_duration_seconds,
    );
    return {
        id,
        tasks,
        totalCostUsd: taskResults.length ? totalCost : null,
        taskDurationSeconds: duration.seconds,
        tasksExecuted: duration.executedTasks,
        componentShas: extractComponentShas(data.environment_info),
        ...extractRunConfig(data),
        startedAt: data.start_time ?? null,
        timePerPassedTask: data.timing?.time_per_passed_task ?? null,
    };
}

// Files matching any pattern are hidden from the Artifacts list — they're
// reconstructible build artifacts, local state, or secrets, not deliverables.
// Keep in sync with _EXCLUDE_PATTERNS in dashboard/src/dashboard/blob.py: the
// upload filter and this display filter must agree on what counts as noise.
export const ARTIFACT_EXCLUDE_PATTERNS = [
    "*/.venv/*",
    "*/__pycache__/*",
    "*.pyc",
    "*/bin/*",
    "*/obj/*",
    "*.dll",
    "*.nupkg",
    "*.pdb",
    "*/node_modules/*",
    "*/.npm-prefix/*",
    "*.lock",
    "*.db",
    "*.db-wal",
    "*.db-shm",
    "*.env",
];

// fnmatch semantics (mirrors Python's fnmatch in blob.py): `*` matches any run
// of characters including `/`, `?` matches one. Everything else is literal.
function globToRegExp(glob: string): RegExp {
    const escaped = glob.replace(/[.+^${}()|[\]\\]/g, "\\$&");
    return new RegExp(`^${escaped.replace(/\*/g, ".*").replace(/\?/g, ".")}$`);
}

const EXCLUDE_RES = ARTIFACT_EXCLUDE_PATTERNS.map(globToRegExp);

export function isExcludedArtifact(relPath: string): boolean {
    return EXCLUDE_RES.some((re) => re.test(relPath));
}

function artifactRank(a: ArtifactRef): number {
    const base = (a.relPath.split("/").pop() ?? a.relPath).toLowerCase();
    return DELIVERABLE_KINDS.has(a.kind) || DELIVERABLE_NAMES.has(base) ? 0 : 1;
}

// Deliverables first, then shallower paths (surfaces root-level sdd.md /
// recommendation.json above deep fixture/scaffolding trees), then alpha.
export function sortArtifacts(artifacts: ArtifactRef[]): ArtifactRef[] {
    return [...artifacts].sort((x, y) => {
        const r = artifactRank(x) - artifactRank(y);
        if (r !== 0) return r;
        const dx = x.relPath.split("/").length;
        const dy = y.relPath.split("/").length;
        if (dx !== dy) return dx - dy;
        return x.relPath.localeCompare(y.relPath);
    });
}

export async function walkArtifacts(
    root: string,
    prefix = "",
): Promise<ArtifactRef[]> {
    const out: ArtifactRef[] = [];
    const entries = await fs
        .readdir(root, { withFileTypes: true })
        .catch(() => []);
    for (const e of entries) {
        const full = path.join(root, e.name);
        const rel = prefix ? `${prefix}/${e.name}` : e.name;
        // Skip symlinks: they're harness scaffolding, not deliverables. codex
        // runs symlink every installed skill into `.agents/skills/uipath-*` so
        // the agent can read SKILL.md off disk (no native Skill tool) — 20 per
        // task, pure noise in the list. Skipping also avoids descending a
        // symlinked dir and enumerating its target's contents.
        if (e.isSymbolicLink()) continue;
        if (e.isDirectory()) {
            // Prune whole dirs (.venv, node_modules, ...) via a probe path so
            // the `*/dir/*` patterns alone decide what to descend into — no
            // hardcoded dir names that could drift from the exclude list.
            if (isExcludedArtifact(`${rel}/_`)) continue;
            out.push(...(await walkArtifacts(full, rel)));
        } else {
            if (isExcludedArtifact(rel)) continue;
            const ext = path.extname(e.name).toLowerCase().replace(/^\./, "");
            const stat = await fs.stat(full).catch(() => null);
            out.push({
                relPath: rel,
                kind: ext || "file",
                sizeBytes: stat?.size ?? 0,
            });
        }
    }
    return out;
}

// ---------- Parsers ----------

function extractBalancedJson(
    text: string,
    openIdx: number,
): string | null {
    let depth = 0;
    let inStr = false;
    let escape = false;
    for (let i = openIdx; i < text.length; i++) {
        const ch = text[i];
        if (escape) {
            escape = false;
            continue;
        }
        if (inStr) {
            if (ch === "\\") escape = true;
            else if (ch === '"') inStr = false;
            continue;
        }
        if (ch === '"') inStr = true;
        else if (ch === "{") depth++;
        else if (ch === "}") {
            depth--;
            if (depth === 0) return text.slice(openIdx, i + 1);
        }
    }
    return null;
}

function previewGlobal(val: unknown): string | null {
    if (val == null) return null;
    if (typeof val === "string") return val.length > 200 ? val.slice(0, 200) + "…" : val;
    if (typeof val === "number" || typeof val === "boolean") return String(val);
    try {
        const s = JSON.stringify(val);
        return s.length > 200 ? s.slice(0, 200) + "…" : s;
    } catch {
        return null;
    }
}

function parseFlowDebug(
    criteria: CriterionResult[],
): FlowDebugResult | null {
    const marker = '"Code": "FlowDebug"';
    type Parsed = {
        Code?: string;
        Data?: {
            finalStatus?: string;
            studioWebUrl?: string;
            jobKey?: string;
            elementExecutions?: Array<{
                elementId?: string;
                elementType?: string;
                status?: string;
                startedAt?: string;
                completedAt?: string;
                error?: { message?: string };
            }>;
            variables?: {
                globals?: Record<string, unknown>;
            };
        };
    };
    // FlowDebug payloads are captured verbatim in the details string of the
    // run_command success criterion that invokes `uip maestro flow debug`. Walk
    // backwards from the marker to find the enclosing JSON object, tolerating
    // whatever stdout/stderr prefix the criterion wraps around it.
    for (const c of criteria) {
        const details = c.details ?? "";
        const markerIdx = details.indexOf(marker);
        if (markerIdx === -1) continue;
        for (
            let head = details.lastIndexOf("{", markerIdx);
            head !== -1;
            head = details.lastIndexOf("{", head - 1)
        ) {
            const blob = extractBalancedJson(details, head);
            if (!blob) continue;
            let parsed: Parsed;
            try {
                parsed = JSON.parse(blob) as Parsed;
            } catch {
                continue;
            }
            if (parsed.Code !== "FlowDebug") continue;
            const data = parsed.Data ?? {};
            const globals = data.variables?.globals ?? {};
            const elements: ElementExecution[] = (
                data.elementExecutions ?? []
            ).map((e) => {
                const id = e.elementId ?? "?";
                const outputKey =
                    `${id}.output` in globals
                        ? `${id}.output`
                        : Object.keys(globals).find((k) =>
                            k.startsWith(`${id}.`),
                        );
                const outputVal = outputKey ? globals[outputKey] : null;
                return {
                    elementId: id,
                    elementType: e.elementType ?? null,
                    status: e.status ?? "Unknown",
                    startedAt: e.startedAt ?? null,
                    completedAt: e.completedAt ?? null,
                    errorMessage: e.error?.message ?? null,
                    outputPreview:
                        outputVal != null ? previewGlobal(outputVal) : null,
                };
            });
            return {
                finalStatus: data.finalStatus ?? null,
                studioWebUrl: data.studioWebUrl ?? null,
                jobKey: data.jobKey ?? null,
                elements,
            };
        }
    }
    return null;
}

interface CommandEntry {
    tool_name?: string;
    tool_id?: string;
    parameters?: Record<string, unknown>;
    duration_ms?: number;
    // Wall-clock bounds of the tool's execution (CommandTelemetry). Present on
    // every harness that times a resolved call; absent on a force-closed one,
    // which was never timed at all.
    execution_started_at?: string | null;
    execution_completed_at?: string | null;
    result_status?: string;
    result_summary?: unknown;
    error_message?: string | null;
    // Approx token size of the tool result the model received, measured from the
    // untruncated result content (computed field on CommandTelemetry). A direct,
    // cache-independent "tool output size" — present whether caching was on/off.
    result_tokens?: number | null;
}

interface ContentBlockEntry {
    block_type?: "thinking" | "tool_use" | "text";
    text?: string | null;
    thinking?: string | null;
    tool_use_id?: string | null;
    is_error?: boolean;
}

interface MessageEntry {
    role?: string;
    started_at?: string | null;
    completed_at?: string | null;
    generation_duration_ms?: number | null;
    content_blocks?: ContentBlockEntry[];
    // API message id. The CLI splits one API response into per-block-kind
    // events that share this id, and parseMessages collapses by it.
    message_id?: string | null;
    // The Task tool_use_id that spawned this message's sub-agent, or null for
    // the main thread. Used to model the cache cascade as a tree.
    parent_tool_use_id?: string | null;
    // Per-message token usage. cache_* keys here are the message-record names,
    // distinct from the iteration token_usage's cache_*_input_tokens.
    input_tokens?: number | null;
    output_tokens?: number | null;
    cache_creation_tokens?: number | null;
    cache_read_tokens?: number | null;
    reasoning_tokens?: number | null;
    model?: string | null;
    // Only on a role="reconciliation" entry: why these tokens are unattributed.
    note?: string | null;
}

// One raw per-call audit row on a turn's `provider_call_costs` list. Snake-case
// as serialized in task.json; mapped to ProviderCallEntry (camelCase).
interface ProviderCallEntryRaw {
    call_id?: string | null;
    cost_usd?: number | null;
    input_tokens?: number | null;
    cache_read_tokens?: number | null;
    cache_write_tokens?: number | null;
    output_tokens?: number | null;
}

export interface TurnEntry {
    commands?: CommandEntry[];
    messages?: MessageEntry[];
    // Model the turn ran on (iteration `model_used`). Used to price the synthetic
    // reconciliation row, which carries no model of its own.
    model_used?: string | null;
    token_usage?: TokenUsageEntry | null;
    // The turn's head and tail: wall ms before the first generation window
    // opened and after the last one closed. Absent on runs predating the
    // capture, and null on a turn that produced no assistant message — in both
    // cases nobody measured, which is a different fact from a measured 0.
    harness_startup_ms?: number | null;
    harness_teardown_ms?: number | null;
    // The turn's tool bucket: the UNION of its main-thread bounded command
    // intervals, written by the collector from the same span set the two above
    // are measured against. Optional for the same reason they are — a run
    // predating the field carries none, which is what routes the task page to
    // computing it from the messages instead.
    tool_union_ms?: number | null;
    // Per-call actual cost + cache audit rows (LiteLLM/open-weight backend);
    // empty/absent on Claude/Bedrock. Surfaced as a standalone per-call table.
    provider_call_costs?: ProviderCallEntryRaw[];
    result_summary?: {
        result?: string | null;
        stop_reason?: string | null;
    } | null;
}

interface TokenUsageEntry {
    // The disjoint fresh slice shown next to the cache columns. (`input_tokens`,
    // also serialized, is the TOTAL prompt input and would double-count them.)
    uncached_input_tokens?: number | null;
    output_tokens?: number | null;
    cache_creation_input_tokens?: number | null;
    cache_read_input_tokens?: number | null;
    total_cost_usd?: number | null;
}

// Token counts summed across all iterations of a task.
export interface TokenTotals {
    input: number;
    output: number;
    cacheCreation: number;
    cacheRead: number;
    total: number;
}

function summarizeCommand(cmd: CommandEntry): string {
    const p = cmd.parameters ?? {};
    // Prefer the first human-readable field the tool provides, in priority
    // order. Falls back to a stringified params object if none match.
    const keys = [
        "description",
        "command",
        "file_path",
        "skill",
        "query",
        "pattern",
    ];
    for (const k of keys) {
        const v = p[k];
        if (typeof v === "string" && v.length > 0) {
            const flat = v.replace(/[\n\t]+/g, " ").trim();
            return flat.length > 140 ? flat.slice(0, 137) + "…" : flat;
        }
    }
    let s: string;
    try {
        s = JSON.stringify(p);
    } catch {
        return "";
    }
    return s.length > 140 ? s.slice(0, 137) + "…" : s;
}

// Cap message-level previews to keep payloads sane on long-running tasks.
// Result previews are stored short anyway (the raw task.json truncates them
// at ~200 chars for most non-Bash tools); we just need a deterministic ceiling.
const RESULT_PREVIEW_CAP = 280;
const TEXT_PREVIEW_CAP = 600;
const THINKING_PREVIEW_CAP = 800;

// Pick the operative arg the agent actually ran with. For Bash that's the
// command string; for Read/Write/Edit it's file_path; for Skill it's the skill
// id; for Grep it's pattern; for WebFetch it's url; etc. Falls through to the
// first non-empty string param if no known key matched.
function pickArgText(params: Record<string, unknown>): string | null {
    const keys = [
        "command",
        "file_path",
        "filePath",
        "path",
        "url",
        "skill",
        "pattern",
        "query",
        // Agent (sub-agent) tool: the operative input is the delegation prompt,
        // not the short `description`. Without this the row showed only the
        // one-line description, so a 1000+ char prompt looked like a tiny input
        // next to a large output-token count.
        "prompt",
    ];
    for (const k of keys) {
        const v = params[k];
        if (typeof v === "string" && v.length > 0) return v;
    }
    for (const v of Object.values(params)) {
        if (typeof v === "string" && v.length > 0) return v;
    }
    return null;
}

function pickDescription(params: Record<string, unknown>): string | null {
    const v = params["description"];
    return typeof v === "string" && v.length > 0 ? v : null;
}

function previewString(value: unknown, cap: number): string | null {
    if (value == null) return null;
    let s: string;
    if (typeof value === "string") {
        s = value;
    } else {
        try {
            s = JSON.stringify(value);
        } catch {
            return null;
        }
    }
    s = s.replace(/[\r]+/g, "");
    if (s.length > cap) s = s.slice(0, cap - 1) + "…";
    return s.length > 0 ? s : null;
}

// ~4 chars/token is the common rough estimate for English/code. The exact
// constant doesn't matter for *splitting* time across parallel tools (it
// cancels in the ratio), but using a real-ish number keeps the helper useful
// if anyone wants a token estimate independently.
const CHARS_PER_TOKEN = 4;

export function approxTokens(params: Record<string, unknown> | null | undefined): number {
    if (!params) return 0;
    try {
        const s = JSON.stringify(params);
        return Math.ceil(s.length / CHARS_PER_TOKEN);
    } catch {
        return 0;
    }
}

// Approximate share of one emission's generated content per block kind, in
// ~tokens. Used to apportion BOTH generation time and output tokens inside a
// mixed-kind emission, so the two can never disagree.
//
// Content size is a proxy, not a measurement: thinking is generated at a
// slower per-token rate than tool args (see thinkingSim.ts), so this
// apportions the emission's own recorded totals rather than claiming to
// measure each kind.
//
// NOT derived from outputTokens. The first pass assigns a raw's ENTIRE
// outputTokens to its tools, so `outputTokens - toolWeight` is always 0
// whenever a tool is present — 150 of 174 sampled Delegate emissions — which
// would produce the exact mirror of the bug this fixes: 100% tool, 0%
// thinking. The weights depend on no output figure at all.
export interface KindWeights {
    thinking: number;
    tool: number;
    text: number;
    total: number;
}

export function kindWeights(
    thinkingChars: number,
    textChars: number,
    toolProxies: number[],
): KindWeights {
    // toolTokenProxies are ALREADY in approxTokens units, so all three terms
    // are the same unit — do not mix chars with tokens here.
    const thinking = Math.ceil(thinkingChars / CHARS_PER_TOKEN);
    const text = Math.ceil(textChars / CHARS_PER_TOKEN);
    const tool = toolProxies.reduce((a, b) => a + b, 0);
    return { thinking, tool, text, total: thinking + tool + text };
}

// Split `amount` across the kinds that are present, in proportion to `w`,
// rounding each and giving the LAST present kind the exact remainder so the
// parts sum to `amount` with no drift.
//
// `tool` is deliberately FIRST, so it is never the remainder kind. The tool
// share is also computed independently in the first pass (it is booked
// per-tool there), and the two must agree exactly — if `tool` took the
// remainder here while the first pass rounded, the two rounders disagree at
// a tie and the parts OVER-sum by 1, which is the double-count this phase
// exists to remove. Keeping `tool` on the rounded branch makes both sites
// compute the identical expression.
function splitByWeight(
    amount: number,
    w: KindWeights,
): { thinking: number; tool: number; text: number } {
    const out = { thinking: 0, tool: 0, text: 0 };
    if (w.total <= 0) return out;
    const kinds = (["tool", "thinking", "text"] as const).filter((k) => w[k] > 0);
    let assigned = 0;
    for (let i = 0; i < kinds.length; i++) {
        const k = kinds[i];
        if (i === kinds.length - 1) {
            out[k] = amount - assigned;
        } else {
            const share = Math.round((amount * w[k]) / w.total);
            out[k] = share;
            assigned += share;
        }
    }
    return out;
}

export function parseMessages(turns: TurnEntry[]): MessageEvent[] {
    const out: MessageEvent[] = [];
    let order = 0;
    for (const turn of turns) {
        // Index in `out` where this turn's rows begin, so the open-weight
        // cost-apportionment pass below can address exactly this turn's rows.
        const turnStart = out.length;
        // Resolve tool_use_id -> CommandEntry per iteration (the id is locally
        // unique). Used to pull execution time + result preview onto tool_use
        // blocks.
        const byToolUseId = new Map<string, CommandEntry>();
        for (const cmd of turn.commands ?? []) {
            if (cmd.tool_id) byToolUseId.set(cmd.tool_id, cmd);
        }

        // First pass: collect assistant messages with parsed block content.
        type Raw = {
            startedAt: string | null;
            completedAt: string | null;
            generationMs: number | null;
            messageId: string | null;
            // null = main thread, string = sub-agent branch.
            parentToolUseId: string | null;
            blockTypes: ("thinking" | "tool_use" | "text")[];
            thinkingParts: string[];
            textParts: string[];
            toolUses: MessageToolUse[];
            toolTokenProxies: number[];
            // Per-kind content weights, computed ONCE at the end of the first
            // pass and read by both the per-tool split there and flush()'s
            // group-level attribution. Stored rather than recomputed so the
            // two cannot drift apart.
            kindW: KindWeights;
            inputTokens: number | null;
            outputTokens: number | null;
            cacheWriteTokens: number | null;
            cacheReadTokens: number | null;
            reasoningTokens: number | null;
            model: string | null;
        };
        const raws: Raw[] = [];
        for (const msg of turn.messages ?? []) {
            if (msg.role !== "assistant") continue;
            const r: Raw = {
                startedAt: msg.started_at ?? null,
                completedAt: msg.completed_at ?? null,
                generationMs:
                    typeof msg.generation_duration_ms === "number"
                        ? msg.generation_duration_ms
                        : null,
                messageId: typeof msg.message_id === "string" ? msg.message_id : null,
                parentToolUseId:
                    typeof msg.parent_tool_use_id === "string"
                        ? msg.parent_tool_use_id
                        : null,
                blockTypes: [],
                thinkingParts: [],
                textParts: [],
                toolUses: [],
                toolTokenProxies: [],
                kindW: { thinking: 0, tool: 0, text: 0, total: 0 },
                inputTokens:
                    typeof msg.input_tokens === "number" ? msg.input_tokens : null,
                outputTokens:
                    typeof msg.output_tokens === "number" ? msg.output_tokens : null,
                cacheWriteTokens:
                    typeof msg.cache_creation_tokens === "number"
                        ? msg.cache_creation_tokens
                        : null,
                cacheReadTokens:
                    typeof msg.cache_read_tokens === "number"
                        ? msg.cache_read_tokens
                        : null,
                reasoningTokens:
                    typeof msg.reasoning_tokens === "number"
                        ? msg.reasoning_tokens
                        : null,
                model: typeof msg.model === "string" ? msg.model : null,
            };
            for (const b of msg.content_blocks ?? []) {
                if (b.block_type === "thinking") {
                    r.blockTypes.push("thinking");
                    if (b.thinking) r.thinkingParts.push(b.thinking);
                } else if (b.block_type === "text") {
                    r.blockTypes.push("text");
                    if (b.text) r.textParts.push(b.text);
                } else if (b.block_type === "tool_use") {
                    r.blockTypes.push("tool_use");
                    const id = b.tool_use_id ?? null;
                    const cmd = id ? byToolUseId.get(id) : undefined;
                    const params = cmd?.parameters ?? {};
                    const argText = pickArgText(params);
                    const description = pickDescription(params);
                    // Crude token proxy: serialized argument byte length. Used
                    // below to weight per-tool generation time across parallel
                    // tool_use blocks emitted in one raw.
                    const tokenProxy = approxTokens(params);
                    r.toolTokenProxies.push(tokenProxy);
                    r.toolUses.push({
                        toolName: cmd?.tool_name ?? "unknown",
                        toolUseId: id,
                        summary: cmd ? summarizeCommand(cmd) : "",
                        argText: previewString(argText, 400),
                        description:
                            description && description !== argText
                                ? previewString(description, 200)
                                : null,
                        // genMs set below after we know how many tool_uses share this raw
                        genMs: null,
                        durationMs:
                            typeof cmd?.duration_ms === "number"
                                ? cmd.duration_ms
                                : null,
                        execStartMs: epochMs(cmd?.execution_started_at),
                        execEndMs: epochMs(cmd?.execution_completed_at),
                        isError:
                            b.is_error === true ||
                            (cmd?.result_status != null &&
                                cmd.result_status !== "success"),
                        resultPreview: previewString(
                            cmd?.result_summary ?? cmd?.error_message ?? null,
                            RESULT_PREVIEW_CAP,
                        ),
                        outputTokens: null,
                        resultTokens:
                            typeof cmd?.result_tokens === "number"
                                ? cmd.result_tokens
                                : null,
                    });
                }
            }
            // ONE weight vector for this raw, apportioning its generation time
            // AND its output tokens across the block kinds it carries. Computed
            // once here so the per-tool figures below and the group-level
            // buckets in flush() cannot disagree.
            r.kindW = kindWeights(
                r.thinkingParts.join("").length,
                r.textParts.join("").length,
                r.toolTokenProxies,
            );
            const kindW = r.kindW;
            // The TOOL SHARE of the raw's generation time, then that share
            // across the raw's own tools by argument size — larger calls
            // plausibly cost more output tokens to generate. Falls back to an
            // even split when all proxies are zero.
            //
            // The share matters: a mixed emission used to hand each tool row
            // the raw's ENTIRE generationMs, so a single tool could render
            // 10000ms directly beneath a 99ms tool total in the same section.
            // For a single-kind tool raw the share is 1, so claude-code's
            // per-tool numbers are unchanged.
            if (r.generationMs != null && r.toolUses.length > 0) {
                const proxies = r.toolTokenProxies;
                const total = proxies.reduce((a, b) => a + b, 0);
                // Short-circuit when the tool IS the whole emission, rather
                // than computing (x*n)/n — which is not bit-identical to x for
                // every IEEE-754 input. Makes "claude-code's per-tool numbers
                // are unchanged" structural instead of empirical.
                const toolGenTotal =
                    kindW.total <= 0 || kindW.tool === kindW.total
                        ? r.generationMs
                        : (r.generationMs * kindW.tool) / kindW.total;
                for (let i = 0; i < r.toolUses.length; i++) {
                    const weight =
                        total > 0 ? proxies[i] / total : 1 / r.toolUses.length;
                    r.toolUses[i].genMs = toolGenTotal * weight;
                }
            }
            // Per-tool output tokens. The TOOL SHARE of the emission's output
            // first (by the same weight vector that splits its generation
            // time, so the two can never disagree), then that share across the
            // raw's own tools by arg-size proxy, exact remainder on the last.
            //
            // The tool share used to be the raw's ENTIRE outputTokens, while
            // flush() ALSO added the whole figure to thinkingOutSum whenever
            // the raw carried a thinking block — attributing the same tokens
            // twice for 93% of Delegate's emissions and inflating the cost
            // simulator's thinking lever.
            if (r.outputTokens != null && r.toolUses.length > 0) {
                // Same expression splitByWeight uses for its `tool` part, so
                // the two sites round identically and cannot over-sum.
                const toolOutTotal =
                    kindW.total > 0
                        ? Math.round((r.outputTokens * kindW.tool) / kindW.total)
                        : r.outputTokens;
                const proxies = r.toolTokenProxies;
                const total = proxies.reduce((a, b) => a + b, 0);
                let assigned = 0;
                for (let i = 0; i < r.toolUses.length; i++) {
                    if (i === r.toolUses.length - 1) {
                        r.toolUses[i].outputTokens = toolOutTotal - assigned;
                    } else {
                        const weight =
                            total > 0 ? proxies[i] / total : 1 / r.toolUses.length;
                        const share = Math.round(toolOutTotal * weight);
                        r.toolUses[i].outputTokens = share;
                        assigned += share;
                    }
                }
            }
            raws.push(r);
        }

        // Second pass: collapse consecutive raws that share a message_id. The
        // CLI splits one API response into one entry per content-block kind,
        // and parallel tool_use lives inside one response, so each response
        // ends up as one MessageEvent.
        let group: Raw[] = [];
        const flush = () => {
            if (group.length === 0) return;
            const head = group[0];
            const tail = group[group.length - 1];
            const blockTypes: MessageEvent["blockTypes"] = [];
            const thinkingParts: string[] = [];
            const textParts: string[] = [];
            const toolUses: MessageToolUse[] = [];
            let genSum = 0;
            let haveGen = false;
            // Each raw is one content-block emission, so its
            // generation_duration_ms attaches to whichever block kind it carries.
            let thinkSum = 0;
            let haveThink = false;
            let textSum = 0;
            let haveText = false;
            let toolGenSum = 0;
            let haveToolGen = false;
            // Generation time in a mixed-kind emission with no apportionable
            // content at all, so it belongs to no kind. Keeps
            // thinkingMs + textMs + toolGenMs + mixedGenMs === generationMs.
            let mixedSum = 0;
            let haveMixed = false;
            let inputTokSum = 0;
            let haveInputTok = false;
            let outputTokSum = 0;
            let haveOutputTok = false;
            let cacheWriteSum = 0;
            let haveCacheWrite = false;
            let cacheReadSum = 0;
            let haveCacheRead = false;
            let reasoningSum = 0;
            let haveReasoning = false;
            // Real per-emission output attributed to thinking: the agent
            // distributes a call's output_tokens across its block-emissions by
            // content length, so a thinking-only emission's output_tokens IS
            // the thinking share (reasoning_tokens is ~always 0 from the SDK,
            // so we don't rely on it). Mirrors the gen-time attribution below.
            let thinkingOutSum = 0;
            let haveThinkingOut = false;
            // Likewise for text: a text emission's output_tokens is its share.
            let textOutSum = 0;
            let haveTextOut = false;
            // First non-null model id in the group — consumed by the
            // cascade-aware thinking-cost simulator to price each message.
            let model: string | null = null;
            for (const r of group) {
                blockTypes.push(...r.blockTypes);
                thinkingParts.push(...r.thinkingParts);
                textParts.push(...r.textParts);
                toolUses.push(...r.toolUses);
                if (model == null && r.model != null) model = r.model;
                if (r.generationMs != null) {
                    genSum += r.generationMs;
                    haveGen = true;
                }
                // ONE weight vector per raw, apportioning both its generation
                // time and its output tokens — that is what keeps the two
                // consistent. Distinct kinds, not array length, so a raw
                // carrying ['tool_use','tool_use'] stays single-kind.
                const kinds = new Set(r.blockTypes);
                const w = r.kindW;
                if (r.generationMs != null) {
                    if (kinds.size === 1) {
                        // The claude-code path: one kind, all of it. Byte-for-byte
                        // as before — these numbers must not move.
                        const only = [...kinds][0];
                        if (only === "thinking") {
                            thinkSum += r.generationMs;
                            haveThink = true;
                        } else if (only === "tool_use") {
                            toolGenSum += r.generationMs;
                            haveToolGen = true;
                        } else {
                            textSum += r.generationMs;
                            haveText = true;
                        }
                    } else if (w.total > 0) {
                        const part = splitByWeight(r.generationMs, w);
                        if (w.thinking > 0) {
                            thinkSum += part.thinking;
                            haveThink = true;
                        }
                        if (w.tool > 0) {
                            toolGenSum += part.tool;
                            haveToolGen = true;
                        }
                        if (w.text > 0) {
                            textSum += part.text;
                            haveText = true;
                        }
                    } else {
                        // Mixed kinds but nothing sizeable to apportion by (a
                        // tokens-only emission, or hidden CoT with empty args).
                        // It belongs to no kind — a missing number beats a
                        // wrong one. Only a POSITIVE amount sets the flag, so a
                        // legal measured 0 does not invent a mixed bucket.
                        mixedSum += r.generationMs;
                        if (r.generationMs > 0) haveMixed = true;
                    }
                }
                if (r.inputTokens != null) {
                    inputTokSum += r.inputTokens;
                    haveInputTok = true;
                }
                if (r.outputTokens != null) {
                    outputTokSum += r.outputTokens;
                    haveOutputTok = true;
                    // The non-tool share only: the tool share was booked
                    // per-tool in the first pass, from THIS SAME vector.
                    if (kinds.size === 1) {
                        if (kinds.has("thinking")) {
                            thinkingOutSum += r.outputTokens;
                            haveThinkingOut = true;
                        } else if (kinds.has("text")) {
                            textOutSum += r.outputTokens;
                            haveTextOut = true;
                        }
                    } else if (w.total > 0) {
                        const part = splitByWeight(r.outputTokens, w);
                        if (w.thinking > 0) {
                            thinkingOutSum += part.thinking;
                            haveThinkingOut = true;
                        }
                        if (w.text > 0) {
                            textOutSum += part.text;
                            haveTextOut = true;
                        }
                    }
                }
                if (r.cacheWriteTokens != null) {
                    cacheWriteSum += r.cacheWriteTokens;
                    haveCacheWrite = true;
                }
                if (r.cacheReadTokens != null) {
                    cacheReadSum += r.cacheReadTokens;
                    haveCacheRead = true;
                }
                if (r.reasoningTokens != null) {
                    reasoningSum += r.reasoningTokens;
                    haveReasoning = true;
                }
            }
            // Per-block output. For a SINGLE-KIND emission it comes straight
            // from the recorded output_tokens (thinking + text here, tools in
            // the first pass) — the agent already split the call total across
            // block-emissions by content length, so there is nothing to
            // re-approximate. A MIXED emission is one recorded figure covering
            // several kinds, so the reducer does apportion it, by kindWeights.
            //
            // These sum to the group's outputTokens EXCEPT for an emission
            // with no sizeable content at all (kindWeights total 0), which
            // attributes its output to no kind: there is no unsplit bucket on
            // the output side, only on the time side. Reachable on claude-code
            // via a sub-agent terminal message with empty result text.
            const textOutputTokens = haveTextOut ? textOutSum : null;
            out.push({
                index: ++order,
                role: "assistant",
                startedAt: head.startedAt,
                completedAt: tail.completedAt,
                generationMs: haveGen ? genSum : null,
                thinkingMs: haveThink ? thinkSum : null,
                textMs: haveText ? textSum : null,
                toolGenMs: haveToolGen ? toolGenSum : null,
                mixedGenMs: haveMixed ? mixedSum : null,
                blockTypes,
                thinkingText: previewString(
                    thinkingParts.join("\n").trim(),
                    THINKING_PREVIEW_CAP,
                ),
                text: previewString(textParts.join("\n").trim(), TEXT_PREVIEW_CAP),
                toolUses,
                inputTokens: haveInputTok ? inputTokSum : null,
                outputTokens: haveOutputTok ? outputTokSum : null,
                cacheWriteTokens: haveCacheWrite ? cacheWriteSum : null,
                cacheReadTokens: haveCacheRead ? cacheReadSum : null,
                // All raws in a group are one emission → one branch; head is
                // representative.
                parentToolUseId: head.parentToolUseId,
                reasoningTokens: haveReasoning ? reasoningSum : null,
                thinkingOutputTokens: haveThinkingOut ? thinkingOutSum : null,
                textOutputTokens,
                model,
                // Rate-card estimate for this message (actual per-call cost lives
                // in the separate providerCalls table, not distributed here).
                costUsd: messageCostUsd({
                    model,
                    inputTokens: haveInputTok ? inputTokSum : null,
                    outputTokens: haveOutputTok ? outputTokSum : null,
                    cacheWriteTokens: haveCacheWrite ? cacheWriteSum : null,
                    cacheReadTokens: haveCacheRead ? cacheReadSum : null,
                }),
                note: null,
            });
            group = [];
        };
        for (const r of raws) {
            if (group.length === 0) {
                group.push(r);
                continue;
            }
            const prev = group[group.length - 1];
            if (prev.messageId != null && prev.messageId === r.messageId) {
                group.push(r);
            } else {
                flush();
                group.push(r);
            }
        }
        flush();

        // After this turn's assistant emissions, surface the backend's synthetic
        // reconciliation entry (tokens billed but never streamed as a generation)
        // as its own row. Booked per-turn by the EventCollector so the four token
        // buckets across the whole stream sum EXACTLY to the run total — that's
        // what lets the dashboard sum the stream instead of reading a separate
        // aggregate.
        for (const msg of turn.messages ?? []) {
            if (msg.role !== "reconciliation") continue;
            out.push({
                index: ++order,
                role: "reconciliation",
                startedAt: null,
                completedAt: null,
                generationMs: null,
                thinkingMs: null,
                textMs: null,
                toolGenMs: null,
                mixedGenMs: null,
                blockTypes: [],
                thinkingText: null,
                text: null,
                toolUses: [],
                inputTokens: typeof msg.input_tokens === "number" ? msg.input_tokens : null,
                outputTokens: typeof msg.output_tokens === "number" ? msg.output_tokens : null,
                cacheWriteTokens:
                    typeof msg.cache_creation_tokens === "number" ? msg.cache_creation_tokens : null,
                cacheReadTokens: typeof msg.cache_read_tokens === "number" ? msg.cache_read_tokens : null,
                parentToolUseId: null,
                reasoningTokens: null,
                thinkingOutputTokens: null,
                textOutputTokens: null,
                // Price the reconciliation row so summing the Cost column across
                // the stream reproduces the turn total. Critical for providers
                // (e.g. OpenRouter/LiteLLM) whose per-message stream is sparse and
                // dumps most tokens into this one row — leaving it uncosted made
                // the visible per-row costs sum to far less than the real total.
                // Excluded from the cost simulator (by role), and the authoritative
                // task total_cost_usd is unaffected (it reads the backend aggregate,
                // not a sum of per-message costUsd), so there is no double-count.
                model: turn.model_used ?? null,
                // Price the residual tokens from the rate card (Claude/Bedrock).
                // Actual per-call cost (LiteLLM backend) is not distributed onto
                // messages — it lives in the separate providerCalls table.
                costUsd: messageCostUsd({
                    model: turn.model_used ?? null,
                    inputTokens: typeof msg.input_tokens === "number" ? msg.input_tokens : null,
                    outputTokens: typeof msg.output_tokens === "number" ? msg.output_tokens : null,
                    cacheWriteTokens:
                        typeof msg.cache_creation_tokens === "number" ? msg.cache_creation_tokens : null,
                    cacheReadTokens: typeof msg.cache_read_tokens === "number" ? msg.cache_read_tokens : null,
                }),
                note: typeof msg.note === "string" ? msg.note : null,
            });
        }

        // Open-weight cost apportionment. A CLI harness that owns its provider
        // (Pi and friends) reports a REAL per-turn `total_cost_usd` from its
        // stream but runs models absent from the rate card, so `messageCostUsd`
        // priced every row null and the Cost column dashes out even though the
        // turn has a real bill. When the rate card priced NOTHING for this turn
        // yet the backend reported a real total, distribute that total across
        // this turn's rows in proportion to their tokens. The column then shows
        // numbers that sum EXACTLY to the turn total (last row absorbs the
        // rounding residual), and so to the task total. Priced harnesses
        // (Claude / Codex / Bedrock) already have per-row figures and are left
        // untouched — this only fills the gap, never overrides. Display-only:
        // the authoritative task total still reads the backend aggregate, not a
        // sum of these costUsd, so there is no double-count.
        // EXCLUDED: turns carrying a `provider_call_costs` audit (the LiteLLM route
        // + OpenCode's open-weight join) book the real per-call cost in the separate
        // ProviderCall table by design. Apportioning the turn total onto message
        // rows too would surface the SAME money twice — once per-row here, once
        // itemised there — reversing the documented "actual cost is no longer
        // distributed onto transcript messages" decision for every historical
        // LiteLLM/OpenCode run. Only a stream-native total with NO per-call audit
        // (Pi and friends) is apportioned.
        const turnRows = out.slice(turnStart);
        const realCost = turn.token_usage?.total_cost_usd;
        const anyPriced = turnRows.some((r) => r.costUsd != null);
        const hasPerCallActuals = (turn.provider_call_costs?.length ?? 0) > 0;
        if (
            !anyPriced &&
            !hasPerCallActuals &&
            typeof realCost === "number" &&
            realCost > 0 &&
            turnRows.length > 0
        ) {
            const weight = (r: MessageEvent) =>
                (r.inputTokens ?? 0) +
                (r.outputTokens ?? 0) +
                (r.cacheWriteTokens ?? 0) +
                (r.cacheReadTokens ?? 0);
            const totalWeight = turnRows.reduce((a, r) => a + weight(r), 0);
            if (totalWeight > 0) {
                let allocated = 0;
                turnRows.forEach((r, i) => {
                    if (i === turnRows.length - 1) {
                        // Last row takes the residual so the column sums exactly.
                        r.costUsd = realCost - allocated;
                    } else {
                        const share = (realCost * weight(r)) / totalWeight;
                        r.costUsd = share;
                        allocated += share;
                    }
                });
            }
        }
    }
    return out;
}

// Project each turn's `provider_call_costs` audit rows (LiteLLM/open-weight
// backend) into the per-call table shape, keyed by iteration index. Turns with
// no rows are skipped, so the result is empty on Claude/Bedrock runs and the
// table doesn't render.
export function parseProviderCalls(
    turns: TurnEntry[],
): { iteration: number; calls: ProviderCallEntry[] }[] {
    const out: { iteration: number; calls: ProviderCallEntry[] }[] = [];
    turns.forEach((turn, iteration) => {
        const raw = turn.provider_call_costs ?? [];
        if (raw.length === 0) return;
        const calls: ProviderCallEntry[] = raw.map((c) => ({
            callId: typeof c.call_id === "string" ? c.call_id : null,
            costUsd: typeof c.cost_usd === "number" ? c.cost_usd : null,
            inputTokens: typeof c.input_tokens === "number" ? c.input_tokens : null,
            cacheReadTokens:
                typeof c.cache_read_tokens === "number" ? c.cache_read_tokens : null,
            cacheWriteTokens:
                typeof c.cache_write_tokens === "number" ? c.cache_write_tokens : null,
            outputTokens:
                typeof c.output_tokens === "number" ? c.output_tokens : null,
        }));
        out.push({ iteration, calls });
    });
    return out;
}

function parseToolCalls(turns: TurnEntry[], max = 200): ToolCall[] {
    const out: ToolCall[] = [];
    let i = 0;
    for (const turn of turns) {
        for (const cmd of turn.commands ?? []) {
            if (!cmd.tool_name) continue;
            out.push({
                index: ++i,
                tool: cmd.tool_name,
                summary: summarizeCommand(cmd),
            });
            if (out.length >= max) return out;
        }
    }
    return out;
}

// ---------- Task detail ----------

// Two-digit, zero-padded replicate dir name, mirroring Python's
// replicate_subdir_name (00, 01, …). Repeated runs of one task live in sibling
// <NN> dirs under the task folder.
export function replicateDirName(replicate: number): string {
    return String(replicate).padStart(2, "0");
}

function replicateContentDir(taskDir: string, replicate: number): string {
    return path.join(taskDir, replicateDirName(replicate));
}

// Row matcher shared by every per-task reader: a row belongs to (taskId,
// variantId) iff both match, with a missing variant_id reading as the default
// arm. Keeping it in one place is what stops the two arms of a multi-variant run
// from resolving to each other's transcript.
function rowMatches(
    t: RawTaskResult,
    taskId: string,
    variantId: string,
): boolean {
    return (
        t.task_id === taskId && (t.variant_id ?? DEFAULT_VARIANT_ID) === variantId
    );
}

// The arm a task URL resolves to when it names none. Only `experiments/
// default.yaml` calls its arm `default`; every other experiment names its own
// (`sonnet`/`opus`, `baseline`, `e2e`/`smoke`), so an experiment run has no
// `default` row at all and a bare /runs/<id>/<task> would match nothing and
// 404. Trends, the watchlist and every pre-variant bookmark still emit exactly
// that form, so an unnamed arm resolves to the task's first arm in the order
// the grid lists them. An explicitly named arm is returned untouched — a URL
// asking for an arm the run does not have still 404s downstream rather than
// quietly rendering a different one.
export async function resolveVariantId(
    runId: string,
    taskId: string,
    requested: string | null,
    source: Source = DEFAULT_SOURCE,
): Promise<string> {
    if (requested != null) return requested;
    const data = isActivationTaskId(taskId)
        ? await readActivationRunJson(runId, source)
        : await readRunJson(runId, source);
    const arms = new Set<string>();
    for (const t of data?.task_results ?? []) {
        if (t.task_id === taskId) arms.add(t.variant_id ?? DEFAULT_VARIANT_ID);
    }
    // No rows (unknown task, unreadable run.json) keeps the default arm, so the
    // caller still 404s the way it did before variants were addressable.
    if (arms.size === 0 || arms.has(DEFAULT_VARIANT_ID)) return DEFAULT_VARIANT_ID;
    return [...arms].sort()[0];
}

// Replicate indices present for a task in this run, ascending (e.g. [0, 1, 2]
// for a task run 3×). Drives the task page's run selector. A non-repeated run
// yields [0] (rows carry no replicate_index → treated as 0); an unknown task
// yields []. Reads the same run.json readTaskDetail matches against.
export async function readTaskReplicates(
    runId: string,
    taskId: string,
    source: Source = DEFAULT_SOURCE,
    variantId: string = DEFAULT_VARIANT_ID,
): Promise<number[]> {
    const data = isActivationTaskId(taskId)
        ? await readActivationRunJson(runId, source)
        : await readRunJson(runId, source);
    const indices = (data?.task_results ?? [])
        .filter((t) => rowMatches(t, taskId, variantId))
        .map((t) => t.replicate_index ?? 0);
    return [...new Set(indices)].sort((a, b) => a - b);
}

export async function readTaskDetail(
    runId: string,
    taskId: string,
    replicate = 0,
    source: Source = DEFAULT_SOURCE,
    variantId: string = DEFAULT_VARIANT_ID,
): Promise<TaskDetail | null> {
    const dir = runsDirFor(RUNS_DIR, source);
    await ensureTaskDir(source.container, runId, taskId, dir, variantId);

    // Activation cases live in the nested activation sub-run; skills tasks in the
    // top-level run. Read the row from whichever run.json owns this task so the
    // trace (linked from the activation page) still resolves.
    const data = isActivationTaskId(taskId)
        ? await readActivationRunJson(runId, source)
        : await readRunJson(runId, source);
    // A run with variants repeats a task_id once per arm and a repeated run
    // repeats it once per replicate, so the row is only identified by all three
    // of (task_id, variant_id, replicate_index). A null replicate_index
    // (repeats disabled) reads as replicate 0.
    const rawRows = data?.task_results ?? [];
    const index = rawRows.findIndex(
        (t) =>
            rowMatches(t, taskId, variantId) &&
            (t.replicate_index ?? 0) === replicate,
    );
    if (index === -1) return null;
    const row = toTaskRows(rawRows)[index];

    const taskDir = taskContentBase(runId, taskId, variantId, source);
    const contentDir = replicateContentDir(taskDir, replicate);
    const task = await readJson<{
        final_status?: string;
        error_message?: string;
        task_description?: string;
        task_config?: {
            resolved?: {
                description?: string;
                initial_prompt?: string;
            };
        };
        success_criteria_results?: RawCriterionResult[];
        post_failure_criteria_results?: RawCriterionResult[];
        iterations?: TurnEntry[];
        // Task-scoped phases either side of the turns. Absent on runs that
        // predate them, which `sumMeasured` maps to null rather than 0.
        setup_ms?: number | null;
        grading_ms?: number | null;
        environment_info?: RawRunJson["environment_info"];
    }>(path.join(contentDir, "task.json"));

    const criteria = parseCriterionResults(task?.success_criteria_results);
    const postFailureCriteria = parseCriterionResults(
        task?.post_failure_criteria_results,
    );

    const artifactRoot = path.join(contentDir, "artifacts");
    // relPath is stored relative to the run root (`<variant>/<task_id>/<NN>/
    // artifacts/...`) so the /api/file route can resolve it against the
    // source's <cacheDir>/<runId> without needing to know the task subdir.
    const artifactPrefix = path.relative(
        path.join(dir, runId),
        artifactRoot,
    );
    const artifacts = sortArtifacts(
        await walkArtifacts(artifactRoot, artifactPrefix),
    );

    const componentShas = extractComponentShas(task?.environment_info);

    const flowDebug = parseFlowDebug(criteria);
    const toolCalls = parseToolCalls(task?.iterations ?? []);
    const messages = parseMessages(task?.iterations ?? []);
    const providerCalls = parseProviderCalls(task?.iterations ?? []);
    // The per-message stream is the authoritative cumulative bill and is
    // preferred whenever it carries token data. Iteration token_usage comes
    // from the SDK ResultMessage snapshot, which is NOT cumulative for
    // cache/input tokens — on a multi-call run it under-reports
    // cache_read_input_tokens by the re-read cascade (each later call re-reads
    // the growing transcript and is billed for it), often 2-3x low. Anthropic
    // bills cache reads per request, so the true total is the sum of each
    // call's usage. parseMessages already collapses per message_id, so this sum
    // doesn't double-count the CLI's repeated usage dicts. Fall back to the
    // iteration aggregate only for runs that never recorded per-message tokens.
    const tokens = selectTokenTotals(messages, task?.iterations ?? []);

    const subAgentUsageByToolId = aggregateSubAgentUsage(messages);
    const {
        startupMs: harnessStartupMs,
        teardownMs: harnessTeardownMs,
        toolMs: storedToolMs,
    } = sumTurnBuckets(task?.iterations ?? []);
    // Through `sumMeasured` for the single-value case too, so the None-vs-0
    // and non-finite rules have ONE implementation: a `?? null` here would
    // pass a NaN straight into the Unaccounted subtraction.
    const setupMs = sumMeasured([task?.setup_ms]);
    const gradingMs = sumMeasured([task?.grading_ms]);

    const taskDescription =
        task?.task_config?.resolved?.initial_prompt ??
        task?.task_config?.resolved?.description ??
        task?.task_description ??
        null;

    // The trailing text-only assistant message lives on the last turn's
    // ResultMessage. Walk from the end so partial/crashed turns earlier
    // in the run don't shadow it.
    let finalAssistantText: string | null = null;
    for (let i = (task?.iterations?.length ?? 0) - 1; i >= 0; i--) {
        const r = task?.iterations?.[i]?.result_summary?.result;
        if (typeof r === "string" && r.length > 0) {
            finalAssistantText = r;
            break;
        }
    }

    return {
        ...row,
        // task.json is the richer source: it carries the trailing text
        // even when the run.json row has no has_final_reply (a salvaged run).
        // Overriding row.hasFinalReply here keeps detail TURNS, Turn
        // timeline header, and the reply row in lockstep.
        hasFinalReply: finalAssistantText != null,
        runId,
        componentShas,
        finalStatus: task?.final_status ?? null,
        errorMessage: task?.error_message ?? null,
        taskDescription,
        criteria,
        postFailureCriteria,
        artifacts,
        flowDebug,
        toolCalls,
        finalAssistantText,
        messages,
        tokens,
        subAgentUsageByToolId,
        harnessStartupMs,
        harnessTeardownMs,
        storedToolMs,
        setupMs,
        gradingMs,
        providerCalls,
    };
}

// Pick the run's authoritative cumulative token totals. When the harness writes a
// reconciliation entry per turn (as claude-code does), the message stream sums
// exactly to the billed total, so the stream wins outright. Otherwise pick the
// more complete of two sources:
//   - iteration token_usage: the harness's own cumulative per-turn figure.
//   - per-message stream sum: deduped per message_id; can UNDER-report
//     sub-agent tokens and fixed prompt overhead.
export function selectTokenTotals(
    messages: MessageEvent[],
    turns: TurnEntry[],
): TokenTotals {
    const fromMessages = sumMessageTokens(messages);
    // Current runs carry a synthetic reconciliation entry per turn, so the
    // message stream sums EXACTLY to the authoritative total — the stream is
    // self-reconciling and authoritative; no separate aggregate is consulted.
    // ("agent tokens" — the competing iteration aggregate — is retired here.)
    if (messages.some((m) => m.role === "reconciliation")) {
        return fromMessages;
    }
    // No reconciliation entry: the stream may under-report (sub-agent tokens,
    // fixed prompt overhead), so take the more complete of the two sources.
    const fromIterations = sumTokenTotals(turns);
    return fromIterations.total >= fromMessages.total ? fromIterations : fromMessages;
}

// Token totals from the iteration token_usage aggregate.
function sumTokenTotals(turns: TurnEntry[]): TokenTotals {
    let input = 0;
    let output = 0;
    let cacheCreation = 0;
    let cacheRead = 0;
    for (const t of turns) {
        const tu = t.token_usage;
        if (!tu) continue;
        input += tu.uncached_input_tokens ?? 0;
        output += tu.output_tokens ?? 0;
        cacheCreation += tu.cache_creation_input_tokens ?? 0;
        cacheRead += tu.cache_read_input_tokens ?? 0;
    }
    return {
        input,
        output,
        cacheCreation,
        cacheRead,
        total: input + output + cacheCreation + cacheRead,
    };
}

// Token totals from the collapsed per-message stream. MessageEvent tokens are
// already summed per message_id group (see parseMessages), so they don't
// double-count the CLI's repeated usage dicts. Captures the per-request
// cache-read cascade but under-reports sub-agent tokens (their emissions aren't
// fully bubbled up) — one of the two inputs selectTokenTotals chooses between.
function sumMessageTokens(messages: MessageEvent[]): TokenTotals {
    let input = 0;
    let output = 0;
    let cacheCreation = 0;
    let cacheRead = 0;
    for (const m of messages) {
        input += m.inputTokens ?? 0;
        output += m.outputTokens ?? 0;
        cacheCreation += m.cacheWriteTokens ?? 0;
        cacheRead += m.cacheReadTokens ?? 0;
    }
    return {
        input,
        output,
        cacheCreation,
        cacheRead,
        total: input + output + cacheCreation + cacheRead,
    };
}

export async function readRunAnalysis(
    runId: string,
    source: Source = DEFAULT_SOURCE,
): Promise<string | null> {
    const dir = runsDirFor(RUNS_DIR, source);
    await ensureRunAnalysis(source.container, runId, dir);
    return fs
        .readFile(path.join(dir, runId, "analysis.md"), "utf-8")
        .catch(() => null);
}

// ---------- skill-doctor report (skill-doctor/ sidecars) ----------

// status.json changes while the doctor runs: a cached copy older than this is
// fetched again. Everything it points at is immutable.
const DOCTOR_STATUS_REFRESH_MS = 60_000;

// The run's skill-doctor report, or null when there is none, it does not parse,
// or its schema_version is not 1. This is the one place that decides which
// files a status implies: a done status.json → the triage file it names, and
// <fixes_dir>/fixes.json → the patches fixes.json lists (any other state,
// retracted included, implies no other file). By default it never throws: a
// doctor file problem must not take the run page down, so a fetch error
// degrades to "no report" (or to the parts that did load) and sets
// fetchFailed. `strict` (for /api/file) lets a storage error other than a 404
// propagate instead, so a click on a patch link can tell "storage down" from
// "not listed"; it then fetches only the one patch `strict` names (no
// opened.json, no other patch).
export async function readRunDoctor(
    runId: string,
    source: Source = DEFAULT_SOURCE,
    { strict }: { strict?: { patch: string } } = {},
): Promise<RunDoctor | null> {
    const dir = runsDirFor(RUNS_DIR, source);
    const base = path.join(dir, runId, DOCTOR_DIR);
    let fetchFailed = false;
    // ensureRunDoctorFile already swallows a 404 (an absent file).
    const get = async (rel: string, refreshAfterMs?: number) => {
        try {
            await ensureRunDoctorFile(source.container, runId, rel, dir, refreshAfterMs);
        } catch (err) {
            if (strict) throw err;
            fetchFailed = true;
            console.error(`skill-doctor: fetching ${rel} failed for run ${runId}:`, err);
        }
    };
    // Read + parse once. A file that exists but does not parse is logged by
    // name only (never its contents), so contract drift is visible.
    const load = async <T>(rel: string, parse: (raw: string) => T | null) => {
        const raw = await fs.readFile(path.join(base, rel), "utf-8").catch(() => null);
        if (raw === null) return null;
        const parsed = parse(raw);
        if (parsed === null) {
            console.warn(
                `skill-doctor: ${rel} for run ${runId} did not parse as contract v1; ignored`,
            );
        }
        return parsed;
    };
    try {
        await get("status.json", DOCTOR_STATUS_REFRESH_MS);
        const status = await load("status.json", parseDoctorStatus);
        if (!status) return null;
        const done = status.state === "done";
        const fdir = done ? status.fixesDir : null;
        const triageRel = done && status.triageFile ? status.triageFile : null;
        const fixesRel = fdir ? `${fdir}/fixes.json` : null;
        await Promise.all([
            triageRel && get(triageRel),
            fixesRel && get(fixesRel),
        ]);
        const [parsedTriage, parsedFixes] = await Promise.all([
            triageRel ? load(triageRel, parseTriage) : null,
            fixesRel ? load(fixesRel, parseFixes) : null,
        ]);
        // A triage or fixes.json that names another run (a copy under the
        // wrong prefix) must not replace this run's Findings or list patches.
        const ofThisRun = <T extends { runId: string | null }>(v: T | null, rel: string | null) => {
            if (!v || v.runId === runId) return v;
            console.warn(
                `skill-doctor: ${rel} names run ${JSON.stringify(v.runId)}, not ${runId}; ignored`,
            );
            return null;
        };
        const triage = ofThisRun(parsedTriage, triageRel);
        const fixes = ofThisRun(parsedFixes, fixesRel);
        // Cached patches are not fetched again (downloadBlob skips them).
        // opened.json is written by the doctor's open step after the fixes, so
        // it may appear or change later: it is refetched like status.json.
        let opened: Record<string, string> = {};
        if (fdir && strict) {
            if (patchIds(fixes).has(strict.patch)) await get(`${fdir}/${strict.patch}.patch`);
        } else if (fdir) {
            await Promise.all([
                ...[...patchIds(fixes)].map((id) => get(`${fdir}/${id}.patch`)),
                get(`${fdir}/opened.json`, DOCTOR_STATUS_REFRESH_MS),
            ]);
            opened = (await load(`${fdir}/opened.json`, parseOpened)) ?? {};
        }
        return { status, triage, fixes, opened, fetchFailed };
    } catch (err) {
        if (strict) throw err;
        console.error(`readRunDoctor failed for run ${runId}:`, err);
        return null;
    }
}

// ---------- run metadata (meta.json sidecar) ----------

// Optional, user-supplied at upload time. Null on pipeline runs and any run
// uploaded before the feature — every consumer must treat null as "no
// metadata" (title falls back to the run id, adhoc defaults false).
//
// `series` puts the run on a series' trend (lib/series.ts). `excluded` is a
// reason string: the run stays in its series' run list but leaves every trend.
export interface RunMeta {
    title: string | null;
    description: string | null;
    adhoc: boolean;
    series: string | null;
    excluded: string | null;
}

interface RawRunMeta {
    title?: string | null;
    description?: string | null;
    adhoc?: boolean;
    series?: unknown;
    excluded?: unknown;
}

const SERIES_KEY_RE = /^[\w.-]{1,64}$/;
const EXCLUDED_MAX_CHARS = 500;

export function parseSeriesKey(raw: unknown): string | null {
    return typeof raw === "string" && SERIES_KEY_RE.test(raw) ? raw : null;
}

export function parseExcludedReason(raw: unknown): string | null {
    if (typeof raw !== "string") return null;
    const trimmed = raw.trim();
    return trimmed ? trimmed.slice(0, EXCLUDED_MAX_CHARS) : null;
}

export async function readRunMeta(
    runId: string,
    source: Source = DEFAULT_SOURCE,
    refreshAfterMs?: number,
): Promise<RunMeta | null> {
    const dir = runsDirFor(RUNS_DIR, source);
    await ensureRunMeta(source.container, runId, dir, refreshAfterMs);
    const raw = await readJson<RawRunMeta>(path.join(dir, runId, "meta.json"));
    if (!raw) return null;
    return {
        title: raw.title ?? null,
        description: raw.description ?? null,
        adhoc: raw.adhoc === true,
        series: parseSeriesKey(raw.series),
        excluded: parseExcludedReason(raw.excluded),
    };
}

// ---------- experiment.json (per-arm aggregates) ----------

export interface ExperimentArm {
    variantId: string;
    tasksRun: number;
    tasksSucceeded: number;
    tasksFailed: number;
    tasksError: number;
    // The pass-rate denominator; null when the file predates the field.
    tasksGraded: number | null;
    // 0-100. Null when nothing was graded.
    passRate: number | null;
    averageDuration: number | null;
}

export interface RunExperiment {
    variantIds: string[];
    arms: Record<string, ExperimentArm>;
}

interface RawVariantAggregate {
    tasks_run?: unknown;
    tasks_succeeded?: unknown;
    tasks_failed?: unknown;
    tasks_error?: unknown;
    tasks_graded?: unknown;
    pass_rate?: unknown;
    average_duration?: unknown;
}

interface RawExperiment {
    variant_ids?: unknown;
    variant_aggregates?: Record<string, RawVariantAggregate> | null;
}

function finiteOrNull(v: unknown): number | null {
    return typeof v === "number" && Number.isFinite(v) ? v : null;
}

export function parseExperiment(raw: RawExperiment | null): RunExperiment | null {
    const aggregates = raw?.variant_aggregates;
    if (!aggregates || typeof aggregates !== "object") return null;
    const declared = Array.isArray(raw?.variant_ids)
        ? raw.variant_ids.filter((v): v is string => typeof v === "string")
        : [];
    const ids = [
        ...declared.filter((id) => Object.hasOwn(aggregates, id)),
        ...Object.keys(aggregates).filter((id) => !declared.includes(id)),
    ].filter(isValidVariantId);
    if (ids.length === 0) return null;
    const arms: Record<string, ExperimentArm> = {};
    for (const id of ids) {
        const a = aggregates[id] ?? {};
        const tasksSucceeded = finiteOrNull(a.tasks_succeeded) ?? 0;
        const tasksGraded = finiteOrNull(a.tasks_graded);
        const reported = finiteOrNull(a.pass_rate);
        // An explicit null means no row produced a verdict; only a file that
        // predates the field gets a rate derived from the counts.
        const passRate =
            reported != null
                ? reported * 100
                : !("pass_rate" in a) && tasksGraded
                  ? (tasksSucceeded / tasksGraded) * 100
                  : null;
        arms[id] = {
            variantId: id,
            tasksRun: finiteOrNull(a.tasks_run) ?? 0,
            tasksSucceeded,
            tasksFailed: finiteOrNull(a.tasks_failed) ?? 0,
            tasksError: finiteOrNull(a.tasks_error) ?? 0,
            tasksGraded,
            passRate,
            averageDuration: finiteOrNull(a.average_duration),
        };
    }
    return { variantIds: ids, arms };
}

export async function readRunExperiment(
    runId: string,
    source: Source = DEFAULT_SOURCE,
): Promise<RunExperiment | null> {
    const dir = runsDirFor(RUNS_DIR, source);
    await ensureRunExperiment(source.container, runId, dir);
    return parseExperiment(
        await readJson<RawExperiment>(path.join(dir, runId, "experiment.json")),
    );
}

export async function readLogTail(
    runId: string,
    taskId: string,
    replicate = 0,
    maxBytes = 200_000,
    source: Source = DEFAULT_SOURCE,
    variantId: string = DEFAULT_VARIANT_ID,
): Promise<string> {
    await ensureTaskDir(
        source.container,
        runId,
        taskId,
        runsDirFor(RUNS_DIR, source),
        variantId,
    );
    const taskDir = taskContentBase(runId, taskId, variantId, source);
    const contentDir = replicateContentDir(taskDir, replicate);
    const logPath = path.join(contentDir, "task.log");
    const raw = await fs.readFile(logPath, "utf-8").catch(() => "");
    if (raw.length <= maxBytes) return raw;
    return `… (truncated, showing last ${maxBytes} bytes)\n\n${raw.slice(-maxBytes)}`;
}

// One user↔agent exchange parsed from conversation.log (simulation runs only).
export interface ConversationTurn {
    role: "USER" | "AGENT";
    turn: number;
    metadata: string | null;
    text: string;
}

// Reads the clean simulation transcript. Returns "" for non-simulation tasks
// (single-shot runs never write conversation.log) — mirrors readLogTail.
export async function readConversationLog(
    runId: string,
    taskId: string,
    replicate = 0,
    maxBytes = 200_000,
    source: Source = DEFAULT_SOURCE,
    variantId: string = DEFAULT_VARIANT_ID,
): Promise<string> {
    await ensureTaskDir(
        source.container,
        runId,
        taskId,
        runsDirFor(RUNS_DIR, source),
        variantId,
    );
    const taskDir = taskContentBase(runId, taskId, variantId, source);
    const contentDir = replicateContentDir(taskDir, replicate);
    const logPath = path.join(contentDir, "conversation.log");
    const raw = await fs.readFile(logPath, "utf-8").catch(() => "");
    if (raw.length <= maxBytes) return raw;
    return `… (truncated, showing last ${maxBytes} bytes)\n\n${raw.slice(-maxBytes)}`;
}

// Splits conversation.log into ordered turns. The header line is:
//   === ROLE (turn N)[ — metadata] ===
// Everything up to the next header (or EOF) is that turn's body.
export function parseConversation(raw: string): ConversationTurn[] {
    const header = /^=== (USER|AGENT) \(turn (\d+)\)(?: — (.*?))? ===$/;
    const turns: ConversationTurn[] = [];
    let current: ConversationTurn | null = null;
    const body: string[] = [];
    const flush = () => {
        if (current) current.text = body.join("\n").trim();
        body.length = 0;
    };
    for (const line of raw.split("\n")) {
        const m = header.exec(line);
        if (m) {
            flush();
            current = {
                role: m[1] as "USER" | "AGENT",
                turn: Number(m[2]),
                metadata: m[3] ?? null,
                text: "",
            };
            turns.push(current);
        } else if (current) {
            body.push(line);
        }
    }
    flush();
    return turns;
}

// Collect every file under a task's folder (`<variantId>/<taskId>/`) for the
// download-as-zip button on the task page. Reuses walkArtifacts so the same
// noise filter (`.venv`, `node_modules`, `*.pyc`, lockfiles, secrets) and
// symlink skip that drive the Artifacts list also shape the zip — plus
// task.json / task.log at the task root, which aren't excluded by any pattern.
// Returns null for an invalid id or a missing/empty task dir.
export async function collectTaskFiles(
    runId: string,
    taskId: string,
    source: Source = DEFAULT_SOURCE,
    variantId: string = DEFAULT_VARIANT_ID,
): Promise<{ relPath: string; abs: string }[] | null> {
    if (!isValidId(runId) || !isValidTaskId(taskId)) return null;
    if (!isValidVariantId(variantId)) return null;
    await ensureTaskDir(
        source.container,
        runId,
        taskId,
        runsDirFor(RUNS_DIR, source),
        variantId,
    );
    const taskDir = taskContentBase(runId, taskId, variantId, source);
    const refs = await walkArtifacts(taskDir);
    if (refs.length === 0) return null;
    return refs.map((r) => ({ relPath: r.relPath, abs: path.join(taskDir, r.relPath) }));
}

export async function resolveSafePath(
    runId: string,
    relPath: string,
    source: Source = DEFAULT_SOURCE,
): Promise<string | null> {
    if (!isValidId(runId)) return null;
    // Dispatch on the normalized path, so "./skill-doctor/…" or
    // "activation/../skill-doctor/…" cannot skip the skill-doctor gate below.
    relPath = path.posix.normalize(relPath);
    if (relPath === ".." || relPath.startsWith("../") || path.posix.isAbsolute(relPath))
        return null;
    const dir = runsDirFor(RUNS_DIR, source);
    // Artifact URLs embed the variant + task subdirs in relPath
    // (`<variant-id>/<task-id>/artifacts/...`) — extract them so the narrow
    // fetch hits the right blobs without pulling the whole run. `activation` is
    // excluded because its prefix nests one level deeper
    // (`activation/default/<task-id>/…`), so parts[0..1] are not (variant, task)
    // there; that case falls through to the run-summary fetch as it always did.
    const parts = relPath.split("/");
    if (parts[0] === DOCTOR_DIR) {
        // skill-doctor/ belongs to the doctor contract, so no experiment arm can
        // live there: a variant of that name would share the blob prefix with
        // the report. Only a fix patch is served from it, and only one that
        // this run's status + fixes.json list (patchIds). readRunDoctor is the
        // one fetch path: it loads status and fixes.json when they are not
        // cached and fetches exactly those patches, so a cold cache or a direct
        // link works and a made-up name costs no blob call. Off with the panel.
        // Strict: a storage error propagates (the route answers 5xx), so it
        // does not read as "forbidden" or "not found".
        if (
            !taskAnalysisEnabled(
                isInternal,
                source.id,
                process.env.EVALBOARD_TASK_ANALYSIS,
            )
        )
            return null;
        const patch = patchIdFromPath(parts.slice(1).join("/"));
        if (!patch) return null;
        const doctor = await readRunDoctor(runId, source, { strict: { patch: patch.id } });
        if (
            !doctor ||
            doctor.status.fixesDir !== patch.fixesDir ||
            !patchIds(doctor.fixes).has(patch.id)
        )
            return null;
    } else if (parts[0] !== "activation" && isValidVariantId(parts[0]) && parts[1]) {
        if (!isValidId(parts[1])) return null;
        await ensureTaskDir(source.container, runId, parts[1], dir, parts[0]);
    } else {
        await ensureRunSummary(source.container, runId, dir);
    }
    const base = path.join(dir, runId);
    const baseReal = await fs.realpath(base).catch(() => null);
    if (!baseReal) return null;
    const candidate = path.resolve(baseReal, relPath);
    if (
        candidate !== baseReal &&
        !candidate.startsWith(baseReal + path.sep)
    ) {
        return null;
    }
    // Canonicalize the target to catch symlinks under the run dir that point
    // outside it. If the target doesn't exist yet, fall back to the lexical
    // candidate so the caller can distinguish "outside dir" from "not found".
    const candidateReal = await fs.realpath(candidate).catch(() => null);
    if (candidateReal == null) return candidate;
    if (
        candidateReal !== baseReal &&
        !candidateReal.startsWith(baseReal + path.sep)
    ) {
        return null;
    }
    return candidateReal;
}

// Delete a run's locally-cached blob copy under `root` so the next view
// re-downloads it from storage. `force: true` makes a never-cached run a
// harmless no-op. Returns false (deleting nothing) for an unsafe id. isValidId
// rejects "." and "..", and the resolved target must still be a strict child
// of `root` before rm can run (a "." id would nuke the cache root, ".." its
// parent), as a second guard.
export async function clearRunCacheDir(
    root: string,
    id: string,
): Promise<boolean> {
    if (!isValidId(id)) return false;
    const base = path.resolve(root);
    const dir = path.resolve(base, id);
    if (dir === base || !dir.startsWith(base + path.sep)) return false;
    await fs.rm(dir, { recursive: true, force: true });
    return true;
}
