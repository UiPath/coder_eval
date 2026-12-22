# Agents

> Conventions and authority order: see [README.md](README.md).

## Token accounting and the reconciliation message

- **Sub-agent token accounting**: There is NO separate per-sub-agent field. Every
  sub-agent generation is captured as a `parent_tool_use_id`-tagged `AssistantMessage`
  in the turn transcript, so per-sub-agent usage is derived by grouping those messages
  on that id (the evalboard's `aggregateSubAgentUsage` does exactly this). Claude
  bubbles its sub-agent's intermediate generations into the parent stream natively, and
  the **terminal** generation (delivered as the Agent tool result, never streamed) is
  synthesized into one via `_synthesize_subagent_terminal_message` from
  `tool_use_result.usage`. Codex reconstructs all child generations from the child
  rollout; both harnesses' turn totals already include sub-agent cost.
  `CommandTelemetry.result_summary` is stored **untruncated** (no 200-char cap) so
  sub-agent returns are preserved whole. Set `CODER_EVAL_RAW_SDK_LOG=1` to dump every
  raw SDK event to the task log for inspection.

- **Reconciliation message (stream self-reconciles to the turn total)**: The per-message
  stream consistently under-reports the authoritative turn total — a fixed prompt slice
  (~512 input tokens on Claude) is billed on no SDK-emitted message, and sub-agent
  input/cache only partially bubbles up. So `EventCollector.build_turn_record` appends
  one synthetic `ReconciliationMessage` (`role="reconciliation"`, in the
  `TranscriptMessage` union) per turn, carrying the per-bucket residual = `token_usage`
  − Σ(assistant message buckets). The invariant: **summing the four token buckets across
  `TurnRecord.messages` (assistant + reconciliation) equals `token_usage` exactly**, for
  both Claude and Codex (Codex's stream is already complete after
  `_recover_subagent_tool_calls`, so its residual is usually 0 and no entry is emitted).
  This is what lets the evalboard SUM the message stream as the source of truth instead
  of reading a separate aggregate ("agent tokens"): `selectTokenTotals` returns the
  stream sum whenever a reconciliation entry is present, and the timeline renders it as
  its own row. It is agent-agnostic (booked at the single `EventCollector` seam),
  carries no cost (cost stays on `token_usage`), and is excluded from generation/turn
  counts and the cost simulator. The LiteLLM open-weight actual-cost join
  (`litellm_cost.apply_actual_cost`) deliberately writes cost at the TURN level only
  (`token_usage.total_cost_usd` = the real OpenRouter bill) plus the per-call
  `TurnRecord.provider_call_costs` audit record; it does NOT touch the message token
  buckets, so `EventCollector` stays the single writer and this invariant holds on every
  backend. The Python `token_usage`/`total_token_usage` aggregate is unchanged and still
  authoritative for budget/judges/reports. The residual is almost always positive; a
  NEGATIVE one means the captured generations over-report some bucket, which is why the
  note's wording is branched — a `-512` entry must not read as "billed but not
  surfaced".

### The result_tokens measure and CE043

`result_tokens` approximates the size of the tool result the model received, derived from the
UNTRUNCATED summary content. It is deliberately cache-independent — available identically
whether prompt caching was on or off — because the alternative, inferring result size from
prompt-cache growth, is unavailable when caching is disabled. Approximate rather than the
API's exact count, but deterministic and always present.

The measure is only meaningful while the summary stays whole. An agent that truncates a
command's output before recording it, as one once did, silently under-reports that command's
result — which is what CE043 forbids. One-line summaries of non-command tool items are
intentionally brief and out of scope; trimming for DISPLAY belongs in the renderers.


## Harness run-limit parity

- **Harness run-limit parity**: a shared `BaseAgentConfig` field must mean the same
  thing on every backend, so a divergence is either fixed or documented — never silent.
  **`run_limits.max_turns` counts main-thread model API calls on every harness**, per
  iteration (each retry and dialog exchange starts at zero). Codex and Antigravity run one
  SDK turn per `communicate()`, so each counts calls from its own stream (Codex
  `thread/tokenUsage/updated`, Antigravity MODEL steps). claude-code keeps the CLI's
  `--max-turns` plus a backstop that counts main-thread `message_id`s. OpenCode and Pi
  stream one `step_start` / `turn_start` per call. The cap is enforced on the same
  loop boundary as the cooperative early stop and finalizes cleanly as
  `max_turns_exhausted` (no crash, no retry); on Antigravity that boundary lives in
  `_drain()`, so the background-work poll loop honors it too.

  The **known unfixed divergences** — which config fields each harness does and does not
  enforce, and the per-harness `agent.plugins[].path` depth (claude-code REQUIRES a
  plugin root holding `skills/` and silently loads NOTHING from a bare skills directory,
  which is the costly direction: no error, every positive row of an activation suite
  scores 0, and the suite reports recall 0.0, reading exactly like a skill that never
  triggers; held to the plugin-root shape for `SKILL_SOURCE_PATH` by CE045) — are the
  table's to state, not this file's. Full table + rationale:
  docs/agents/HARNESS_PARITY.md.

## Codex compaction usage metadata

Codex emits usage for the compaction model response, then emits another usage update
after estimating the replacement context. The estimate has zero input, output, cache
and reasoning deltas. Within a compaction lifecycle, that later bookkeeping update
still updates usage and transcript capture but does not begin another model call.
The first compaction usage update counts even when its reported deltas are zero;
completion clears the lifecycle before ordinary model and tool calls resume.

The source contract is visible in the pinned CLI's `openai/codex` tag `rust-v0.156.1`:
`compact.rs` calls `update_token_usage_info` and then `recompute_token_usage`, each of
which emits a `TokenCount` event. The app-server forwards both as
`thread/tokenUsage/updated`. An ordinary tool call's next-call reservation remains
unchanged. An estimate outside compaction keeps the existing accounting behavior.

## Shared turn lifecycle

Every adapter drives the same skeleton, on the base class: `_begin_turn()` resets the
pending slot and bumps the iteration counter, `_end_turn_ok()` marks the turn clean, and
`_mark_stopped()` closes the agent. Before raising on a mid-turn failure an adapter sets
`pending_turn` to a `crashed=True` `TurnRecord` and raises bare, which is what lets the
orchestrator drain the partial record and un-bump the iteration.

The record is BUILT before `_end_turn_ok()` on every harness: a failure inside the
reduction is a failed turn, and `_end_turn_ok` would already have cleared the rollback
flag `discard_pending_turn` needs.

`run_limits.max_turn_retries` bounds replay of the entire `communicate()` call at
the shared orchestrator wrapper. Benchmarks can set it to zero when replay would
change the measured trajectory. Unset preserves the existing error-category
policy. The executor's total-attempt cap includes the first call and is checked
before backoff, after the failure callback drains the partial. A larger cap cannot
make a rejected error category retryable. Agent/provider internal retries and
setup retries keep their own policies.

Three exit paths converge on `finalize`, and it is idempotent on all of them, because the
protocol allows EXACTLY ONE `AgentEndEvent` per `communicate()`: the clean return, the
crash/timeout kernel, and the outer `except` that can fire *after* a normal finalize (a
failure while building the record). The first call wins, so a late crash cannot emit a
second terminal event into the caller's `stream_callback` — it still raises, so the
failure is not swallowed.

`TurnEndStatus` mirrors `AgentEndStatus` value-for-value precisely so the conversion in
`finalize` is total: an unmapped future member raises loudly instead of silently
bucketing to COMPLETED.

Status precedence is the same everywhere: timeout > stopped_early > max_turns_exhausted >
completed. `stopped_early` outranks the cap because an armed criterion deciding the
outcome is the more specific reason to have cut the run, and every loop checks it first.

## Why a post-stop exception is not a crash

Once the loop has broken on purpose — a cooperative stop or the turn cap — an exception
raised while tearing the stream down must NOT be escalated. Escalating triggers the
orchestrator's retry with the watcher's decision still latched, so the retry stops at turn
0 having spent nothing useful; a cap-break is the same shape, where the retry burns the
budget again and re-hits the cap. `ended_cleanly` is the guard.

## Why the constructors declare every kwarg

`create_agent` calls `agent_class(config, route=route, **kwargs)` through a
`cast(Any, ...)`, so pyright checks nothing at the call site; a `**_` sink would mean
nothing checks it at runtime either. The orchestrator depends on that `TypeError` as a
signal — it gates `cost_log_tags` on `supports_cost_log_tags` precisely because the
agent-agnostic factory would otherwise forward it into constructors that do not declare
it. A mis-gated kwarg must be loud, not silently dropped.

`route` is accepted for factory parity and deliberately unused by the CLI-driven
harnesses: those CLIs own their own provider configuration.

## First-generation window seeding

`harness_startup_ms` is defined as the wall clock from the turn starting until the harness
first observed model output, and that instant is also where the first generation window
opens — which is what keeps the head and the generation disjoint so the four-bucket
identity closes.

Without the re-seed the mark is stamped when the turn state is built, BEFORE
`AgentStartEvent` is emitted, so the head is a small negative that `decompose_turn` clamps
to `0.0` — a clamped inversion published as "measured, and instant", the exact confusion
CE058 exists to prevent. The fault is not the clamp: the head was measured against the
WRONG INSTANT. Everything the harness spent booting, resolving a provider and reaching its
first token was booked as msg0's generation instead — ~3.6 s per turn on claude-code,
~4.7 s on Antigravity against a later-window median of 3.3 s.

**ONCE PER TURN, and that is the whole contract.** The seeding hook runs for every stream
event; re-seeding on each would stop the windows tiling and drop the gap before the next
emission — a tool result landing, then the next request going out — into no bucket at all,
which is the defect Pi shipped with. The flag needs no reset: a fresh turn state (and a
fresh `TurnClock`) is built per `communicate()`, so it is per-attempt by construction. If
a future harness reuses a turn state, the reset belongs there.

A turn that never observes model output keeps the turn-entry mark and clamps to `0.0`
exactly as before. That is the correct degradation, not a gap.

**Antigravity gates on the Step SOURCE.** `StepSource` carries `SYSTEM` and `USER` besides
`MODEL`, and `StepType` carries `SYSTEM_MESSAGE` / `COMPACTION` / `FINISH`; the SDK's event
processor queues every `step_update` verbatim, so a turn can legitimately open with one.
Seeding on such a Step would put the mark BEFORE the model spoke and hand the remainder
back to msg0's generation — the defect the seeding exists to remove. The same gate guards
text streaming.

What differs between claude-code and Antigravity is not in-process versus subprocess —
both spawn a binary. Antigravity spawns its `localharness` ONCE, in `start()`, and holds
it across every `communicate()`, so there is no boot inside a turn for the head to
contain: it is dispatch plus time to first token. claude-code spawns a fresh CLI per turn
and fuses that boot in. The head means the same thing on both; only its COMPOSITION
differs, which is a real property of the harness rather than a measurement artifact.

**One route is operator-reachable and worth knowing.** claude-code sets
`include_partial_messages=True` BEFORE spreading `**self.config.sdk_options`, so
`-D agent.sdk_options.include_partial_messages=false` turns the raw stream off, and with
it the re-seed — the head silently returns to the clamped `0.0` it used to publish.
Nothing warns; the degradation is safe but the number changes meaning.

## Per-harness generation marks

Where each reducer OPENS its window — the one genuinely harness-shaped timing decision
left. The central rule this sits under (raw windows, one subtraction seam, and why
interleaving versus tiling does not matter to it) is
[timing.md § Where a reducer's window opens](timing.md); do not restate it here.

- **claude-code** tiles from the previous emission's arrival. The mark is deliberately
  NOT advanced when a tool result arrives: resetting it there opened the next window at
  the instant the RESULT landed rather than at the previous window's close, so everything
  between the tool finishing and its result reaching the handler (SDK transport, CLI
  processing, next-request dispatch) fell into no bucket. Measured on
  `tasks/dataset_example.yaml`: a 21.5 ms `Write` followed by a 2511.7 ms round trip —
  21% of an 11.7 s turn accounted to nothing. A tool-heavy shape hides this because the
  tool union absorbs the interval; a fast tool leaves it exposed.
- **OpenCode** tiles from the previous `step_finish`. The CLI announces a step only once
  it is already producing one, so a window bounded by `step_start` drops the model time
  that PRODUCED the step. Measured on `tasks/hello_date` with a live claude-haiku-4.5: two
  gaps of 857 ms and 851 ms carrying no tool (the `Write` inside them took 7 ms), 24% of
  the turn's wall clock — enough on its own to hold OpenCode above the evalboard's 25%
  "Unaccounted" red threshold.
- **Pi** tiles from the previous `turn_end`. It was the only harness measuring from its
  own `turn_start`, so the wall clock between one `turn_end` and the next `turn_start` —
  the model time that PRODUCED that turn — fell into no bucket at all.
- **Codex** tiles from the previous flush's end. The SDK stamps an item with the moment it
  began EXECUTING, so seeding from it discarded the gap between the last item's completion
  and this one's start. Measured on `tasks/hello_date`: a `Write` emission spanning 2 ms
  reported 98 output tokens while 2694 ms of real generation sat in the preceding gap;
  across that turn only 15.8% of the 17 s wall clock was accounted for.
- **Antigravity** does not tile at all — it interleaves the tool INTO the window. Do NOT
  "simplify" it to resetting the mark when a tool ends — that loses
  real model time: measured on run `2026-09-09_04-18-50`, task
  `skill-rpa-uia-google-search`, a harness-local `Read` closed 8 ms after it opened while
  6.4 s of model time separated the two flushes around it. Publishing the RAW window
  handles that case AND its opposite (a 43 s `Bash`, where the model time really is the
  flush-to-DONE remainder).

On every harness the mark advances ONLY after a flush that actually appended a message: a
step that never finished published nothing, so tiling past it would attribute its time to
whichever step finishes next.

Pi and OpenCode also clear the step's own start stamp at flush, because it has been SPENT
into the message. It is passed to `close_window` as `item_start`, whose `min()` pulls the
window open to cover it; left in place, a second `turn_end`/`step_finish` with no
intervening start — a duplicate or replayed line, which these reducers promise to survive
— reopens the next window back at the previous step's start and publishes that whole span
a second time (reproduced on Pi: 3000 ms of generation for a 2000 ms turn). Pi clears its
text and tool-id lists for the same reason: otherwise the previous turn's text is
re-emitted as its own assistant message and the same `tool_use_ids` are re-listed, so one
tool call appears to belong to two generations.

There is no per-step span list to reset any more, and that whole class of defect went with
it: the central subtraction sees every span at once and clips each to the window it
overlaps, so a call closing in the gap before a step start needs nobody to remember it.
The rule that used to live there was wrong once on OpenCode — clearing at `step_start`
wiped the span before `step_finish` could subtract it, a 100% overstatement of that window.

The OpenCode gap case is reachable only through the NON-TERMINAL tool path. The CLI
normally emits one already-`completed` event per call, and that call closes inside the
step that opened it. That is why the measured corpus shows 0.00% for this case, and why
`TestToolSpansSurviveTheStepBoundary` drives `_OpenCodeTurnState` directly instead of a
recorded stream.

The Pi inter-turn gap is small in practice: measured across 25 real window pairs, the
median was 0.25 ms and the maximum 0.75 ms. The fix is worth
keeping mainly because the tool spans must keep working once the gap closes, which
`tests/test_pi_agent.py::TestToolSpansSurviveTheTurnBoundary` pins.

An Antigravity call that is still running when a flush cuts the window must have its
already-elapsed part taken out of that window. Subtracting only CLOSED intervals published
that part as model time while the call's own `duration_ms` counted it again, and because
the windows cover the turn end to end, there is no slack to absorb it. Measured on `tasks/hello_date`
with a live gemini-3.1-pro-preview: a `Bash` opening 1.7 ms before the flush drove
Σ generation + Σ command 0.26 ms PAST the turn's own `duration_seconds`, on a turn whose
entire headroom was 1.4 ms. Four sibling runs passed by 1.2-8.7 ms out of ~12 s, so the
defect was a coin flip per run. `tests/test_antigravity_agent.py::test_a_tool_still_open_at_the_flush_is_not_generation_time`
pins it.

## Provider denials versus business text

AgentCrashError carries an optional category assigned by the adapter. The categorizer
honors it before legacy message matching; an unclassified AgentCrashError is always a
retryable crash. Diagnostic prose, stderr and task content cannot disable its retries.

Claude reports root AssistantMessage.error and ResultMessage.api_error_status; a clean
result clears earlier recoverable error metadata. Codex reports Turn.error.codex_error_info
and its HTTP status. Delegate reports structured host statusCode/code fields. Wrapped
provider exceptions retain their structured status/code at the shared crash boundary.
HTTP 402 or a typed billing denial is terminal; HTTP 429 is rate-limited and retryable.
No retry defaults or per-question limits change.

## Why a clean exit can still be a crash

An exit code of 0 with no telemetry is indistinguishable from a real pass in every
aggregate, and file-based criteria can still score it SUCCESS. Worse, a turn with no
tokens is one whose `max_total_tokens` / `max_usd` gates could never have tripped no
matter how much the run actually billed. So the CLI harnesses crash rather than score:

- **Vocabulary drift** — a clean exit that recognized NO event from the harness's known
  set. This has happened: OpenCode once parsed the `session.next.*` server vocabulary
  instead of the CLI's own and scored SUCCESS 1.0 with zero turns and zero tokens.
  Only CONTENT events may count. A housekeeping event that every stream sends (grok's
  opening `available_commands`) satisfies a "recognized anything" guard on every real
  stream, so a CLI release that renames the content events would still score. Grok Build
  keeps one `{event_type: handler}` table that is both the router and the counted set;
  housekeeping events are known but not counted. Pi still counts its startup `session`
  event (tracked in `.claude/harness-candidates.md`).
- **Finished steps with no tokens** (OpenCode; Grok Build keys on its `end` line) — the
  same outcome one layer down. Keying
  on "recognized nothing" alone left it reachable: a `step_finish` carrying no `tokens`
  key recognizes three events, books an all-zero `TokenUsage`, and `EventCollector` maps
  that to `token_usage=None` — a COMPLETED turn with no tokens, no cost, no warning. The
  arm keys on a step the CLI reported as FINISHED, its own claim that a generation
  completed, rather than on `usage.is_empty()` alone, which would also condemn a stream
  cut before any step could finish.
- **A terminal provider error** (Pi, OpenCode, Codex) — `pi -p` exits 0 after exhausting its
  internal retries, so without the crash the turn books as a clean COMPLETED
  (`FinalStatus.FAILURE`, category "failed"), silently depressing the measured pass rate.
  Crashing routes it to `FinalStatus.ERROR`, which is excluded from outcomes.
  Codex reports the same thing differently: its `turn/completed` arrives normally but
  carries `turn.status == failed` and a `TurnError` (for example `rateLimitExceeded`
  after its own stream retries ran out). The harness reads that status and crashes, with
  the provider's message, so `categorize_error` routes a rate limit to
  `AGENT_RATE_LIMIT` and its retry budget like any other agent crash.
- **A CLI that closed its stream but would not exit** within the grace period.

Every arm is gated on `stopped_early` / `max_turns_exhausted`, because an intentional cut
can land before the clearing event arrives. Pi's error case shows why: `error_message` is
set at an error `turn_end` and cleared only by a LATER non-error `turn_end`, but a
`max_turns` / `should_stop` cut can fire at the next `turn_start`, leaving a stale error
from a turn Pi was still retrying. Without the guard that clean, budget-exhausted cut
would crash and burn retries, contradicting the documented "finalizes cleanly as
`max_turns_exhausted`, no crash" contract.

OpenCode has one escape hatch, `require_token_telemetry`, for a provider or auth mode that
reports no usage at all — where crashing every turn makes the harness unusable rather than
merely imprecise. It deliberately does NOT cover vocabulary drift: that arm has silently
zeroed a whole run before, and no provider quirk explains it.

The OpenCode golden fixtures (`tests/_fixtures/golden_streams/opencode_fixtures.py`) mirror
events captured from a live `opencode run --format json`, in the CLI's own compact
vocabulary (`step_start` / `step_finish` / `text` / `tool_use`, payload under `part`). The
`session.next.*` names in the server's OpenAPI schema describe `opencode serve`'s SSE
surface, not the CLI stream, so "correcting" a fixture toward them re-creates the
zero-telemetry vocabulary drift above. The fixtures need no import guard because
`pyproject.toml` declares `opencode = []`: there is no Python package to skip on.

## Token accounting, per harness

Keep the buckets straight: `uncached_input_tokens` is the FRESH prompt slice only, because
cost bills it at the input rate and the cache buckets separately.

- **claude-code** prefers `ResultMessage.model_usage`, the SDK's cumulative per-model
  billing; summed and priced at list rates it equals `total_cost_usd` exactly, and it
  captures sub-agent consumption the assistant-message stream does not. The per-call
  telemetry sum is the fallback (exact only when every token-bearing emission carries an
  id), and the `usage` snapshot the last resort. Cost is backfilled from the rate card
  when a turn was timed out or killed, so there is no terminal `ResultMessage` — the
  tokens are already captured, so this is pure pricing.
  `model_usage` and `total_cost_usd` count the whole SESSION: a CLI resumed with
  `resume=` restores the running totals it saved on exit, so a dialog's turn N reports
  turns 1..N (`usage` and `num_turns` stay per-turn). `_turn_usage_slice` subtracts what
  the same session last reported, from any ResultMessage, error or not, since the CLI
  saves on every exit. Summing unsliced snapshots shows as a reconciliation row equal to
  the previous turn's total (200/200 multi-turn tasks of a 2026-10-07 Haiku 5.5 run),
  and inflates the simulator's tokens the same way. A counter that moved
  backwards means no restore, and the snapshot is booked whole. A killed turn reports
  nothing, so if its CLI saved totals, the next turn absorbs its usage.
- **Codex/OpenAI** report `input_tokens` INCLUSIVE of the cached prefix, and bill no
  separate cache-write fee. So the fresh slice is `input - cached`, `cache_creation` is 0,
  and `cache_read` is `cached`.
- **OpenCode** is the one stream where the convention must be decided per step: `input`
  is either already the fresh slice (flat, `total = input + output + reasoning + cache`)
  or inclusive of the cache (nested, the OpenAI `prompt_tokens` convention). The stream's
  own `total` arbitrates, so a CLI upgrade that flips the convention re-classifies itself
  instead of silently mis-booking a bucket. With no cache traffic the conventions agree.
- **Pi** reports the fresh slice directly, so it maps straight across.
- **Grok Build** passes the provider's usage through, so where reasoning is counted
  depends on the endpoint and the API backend. See § Grok Build, "Where reasoning is
  counted".
- **Gemini/Antigravity** reports `prompt` (with `cached` a subset), `candidates` and
  `thoughts`. Fresh input is `prompt - cached`, cache_read is `cached`, cache_creation is
  0 (no cache-write fee), and output is `candidates + thoughts` — Gemini bills thinking as
  output.

`reasoning` bills at the output rate everywhere and is often reported apart from `output`
(not on Bedrock, any Responses endpoint or an unknown host — see § Grok Build). Where it is apart, it is
folded into the turn total while the per-message record keeps it separately.

## Why token-shape drift warns instead of raising

A bare `int()` raises on anything non-numeric, which `communicate`'s `except Exception`
turns into an `AgentCrashError` (`max_retries=2`) — so ONE mistyped bucket burns three
full attempts and lands the task as ERROR. That is the opposite of the policy every
neighbouring field follows. A changed type in the `tokens` dict is drift, so it is
reported once per turn and the turn survives on the buckets it could read. It is also what
makes the "never raises on bad input" line-handler contract true.

The event-vocabulary check cannot see inside `usage`, which is why the CLI harnesses carry
extra guards: a renamed or absent `usage` object, an all-zero bucket set, and a
`totalTokens` that no longer reconciles with the summed buckets each warn once. Without
them a CLI upgrade silently zeroes the run's tokens and cost and blinds the budget gates.

## Cost: the stream versus the rate card

A non-zero cost the CLI reported always wins — it is the provider's own accounting, and on
OpenRouter per-request routing makes it strictly better than a static headline rate. The
rate card fills two gaps that would otherwise book tokens with no money:

- the stream reported no cost at all (a provider or auth mode that omits it, or a turn
  that died before its first finished step), or
- it reported `0` for tokens the rate card prices above zero. OpenCode reports 0 when its
  own model registry has no price for the model, or under subscription-style auth; a true
  $0 and a present-but-always-zero cost field are indistinguishable from the stream alone,
  and understating cost silently defeats `max_usd`, which is the worse failure. A
  genuinely free model has an all-zero rate entry (or none), so it still resolves to 0.

The Claude SDK's own `costUSD` is a client-side estimate assuming Anthropic pricing, so it
is wrong for an open-weight model behind LiteLLM and is repriced from the token buckets at
the model's real rate. The buckets are untouched, so the reconciliation invariant holds —
only the cost scalar changes. An unpriced model sets the cost to `None` (an honest N/A)
**and warns**, because a silent `None` makes the orchestrator skip the `max_usd` gate with
no diagnostic.

## Codex rollout rebuild

Codex runs every sub-agent on its own child thread whose events never reach the parent
stream, and that thread persists with *Limited* rollout policy, which drops
`commandExecution` events. So neither the live stream nor `thread.read` surfaces the
sub-agent's shell commands, and `thread/tokenUsage/updated` only ever reports the PARENT
thread. (The commands a code-mode script runs are the exception: they persist as
`item_completed` records, below.)

But the child rollout ALWAYS persists the raw `function_call` / `local_shell_call` /
`custom_tool_call` ResponseItems and a `token_count` event with the child's cumulative
usage. Recovery mines that file, emitting one `CommandTelemetry` per inner call plus one
nested `parent_tool_use_id`-tagged `AssistantMessage` carrying that generation's real
tokens — which `_fold_subagent_tokens` then sums into the turn total, reaching the same
end state Claude gets naturally.

Recovery runs on a turn-cap stop, and that is deliberate: it is the only writer of those
tagged messages, so skipping it drops the child threads' spend from the run's cost
entirely. A cap is a routine ending, so paying ~2 s of rollout polling beats under-
reporting spend on every capped run that spawned a sub-agent. The recovered calls land in
the trajectory beyond the cap's count, the same way a force-closed orphan does — the cap
bounds what the model was allowed to DO, not what the record may explain. It is still
skipped on a cooperative stop: an armed gate has already decided the run, and children may
have no rollout yet.

The rollout file can lag the parent's `turn/completed` by a beat (the recorder flushes on
a background task), so the lookup polls ~2 s — but bails immediately when
`<home>/sessions` does not exist at all, since no flush can ever land there.

Codex multi-agent v2 moved the spawn off the collab item. A v1 spawn is a
`collabAgentToolCall` that names the child in `receiver_thread_ids`; a v2 spawn is a
`subAgentActivity` item with `kind: started`, `id` = the spawn call id and
`agent_thread_id` = the child, and its `wait` names no child at all. `_tool_item_root`
maps a `started` item onto the v1 spawn shape where items enter the turn state, so one
path registers both, and registers a child once: a repeated spawn item would otherwise
mine the rollout twice and double the child's rows and tokens. The other kinds
(`completed`, `interrupted`, `interacted`) are notices about a spawned child, dropped
there, so they neither become rows nor open a parent model call.

A child's tool calls come in two shapes. A direct call is a function call, and its output
header carries the exit code. A code-mode call is a custom tool `exec` whose input is a
JavaScript script, often several shell calls in a `Promise.all`. Its output tells only
whether the SCRIPT ran to the end: `tools.exec_command` hands a non-zero exit code back to
the script and does not throw, so `Script completed` is not a command result. The script
source is not parsed — a command built from a variable or a loop defeats any parser, and
the source holds no exit code. Instead, while a script runs, Codex writes an
`item_completed` record per shell command (`CommandExecution`: argv, exit code, output)
and per patch (`FileChange`), and those records ARE the script's rows, each with its own
result. A script that left no record stays one `exec` row, not a `Bash` row: its
JavaScript is not a shell command. The argv's login-shell wrapper (`/bin/zsh -lc <cmd>`)
is stripped, so a record's row reads like a direct call's.

A record names no script, so it goes to the newest script whose source holds its
command. A command can outlive its script: `tools.exec_command` returns at the call's own
`yield_time_ms` with a session id, the script ends, and a later script polls the command
with `tools.write_stdin`. The text match then gives the record to the script that started
the command, so that script is not also left as an `exec` row that repeats the command.
The match decodes the source's string escapes and then ignores backslashes. A multi-line
command is a `"a\nb"` literal in the source but holds real newlines in its record; in a
recorded 0.147 TUI thread, 3 of 10 such commands outlived their script and, undecoded,
went to a later one. The source also escapes the backslashes and double quotes that the
command holds; without ignoring backslashes, no record of a real 0.156.1 Windows e2e child
matched. A record that matches no source goes to the newest script: dropping it
would lose a command built from a variable, the miss this recovery exists to prevent,
while a wrong guess only moves the row to another generation. A record whose id is a
direct call's is dropped, so a direct call is never counted twice. Seen on real CLI
0.156.1 runs, v1 and v2 children alike: the records sit between the script call and its
output, before the generation's `token_count`, and a 45-second command was polled as
described. Headless threads through 0.147 (the 0.144 SDK, 0.147 `codex exec`) write no
`CommandExecution` records, so there a code-mode script stays one `exec` row and its
commands are not recoverable. The 0.147 TUI and 0.155.1 (the SDK floor) write them, as do
0.156.1 and 0.162, on Windows too.

A call with no result is `unknown`, never a success, so `require_success` does not credit
it: an interrupt cut it off, it still ran after its yield time, or `wait` stopped it. The
abort output is matched whole, so a command that prints `aborted by user` keeps its exit
code. The `wait` or `write_stdin` call that later returns the result is a row of its own
and does not change the yielded call: the records already carry each command's exit code,
so only a yielded script that ran no command, or a direct `exec_command` that a direct
`write_stdin` polls (no recorded run has one), stays `unknown`. A resuming call stays a
row because a generation that only resumed would otherwise hold no block, and the recovery
drops such a generation with its tokens; so each poll is one row, where the parent stream
records a polled command once. The abort forms come from `abort_message` in
`core/src/tools/parallel.rs` (only `exec_command` gets the wall time). A script yields
after `DEFAULT_EXEC_YIELD_TIME_MS` (10 s); about 8% of the scripts in recorded 0.144 to
0.147 threads yielded.

A spawn with `fork_turns` copies the parent's history, tool calls included, into the head
of the child's rollout. In a forked rollout (`session_meta` carries `forked_from_id`),
parsing starts at the first `thread_settings_applied` with the child's thread id, so the
parent's commands are not credited to the child. A non-forked rollout is parsed whole:
that event also appears mid-thread on a settings change. A fork without that event is
also parsed whole, with a warning, so a format change that would credit the parent's
commands to the child shows in the logs.

The thread-cumulative baseline is the other half. `ThreadTokenUsage.total` counts the whole
THREAD, and the Codex thread is created once per task and reused, so by turn N it still
carries turns 1..N-1. The orchestrator sums per-turn usages, so handing it the cumulative
figure books turn 1 again on turn 2 and turns 1-2 again on turn 3 — a sum of prefix sums,
inflating an N-turn task by roughly (N+1)/2. Subtracting the previous turn's snapshot
leaves this turn. A total that moved BACKWARDS means the thread restarted, so the snapshot
is already turn-local and is returned whole rather than clamped to zero.

On a crash the SDK total never arrives and the per-generation tokens on the flushed
messages are used instead — but the baseline must still advance past them, or the next
turn's delta re-books everything the crashed turn already reported.

## Why the generation is split into sub-messages

Codex flushes one generation as up to two `AssistantMessage`s — thinking and action —
sharing one `message_id` and one pair of bounds. The FIRST carries the generation's
input/cache, because those are per-CALL billing figures that must not be split; the rest
carry 0 so per-`message_id` sums do not double-count. Generation TIME is different: it is
a property of the content, so it is apportioned by output-token share, with the last part
taking the remainder. Concentrating it on the first reported the thinking row as the
entire generation and the action row as instant.

Sharing the bounds is what makes the split safe: the central subtraction groups the two
parts and takes the tool overlap out ONCE rather than once per part.

This weighs by output tokens while the evalboard's own mixed-emission split weighs by
CONTENT SIZE. Deliberate, not an oversight to unify — here the SDK hands over a real
per-spec token count, so there is no need to approximate one from content length.

## Antigravity Step interleaving and the background poll

`receive_steps()` exhausts with a tool call still open when the model kicks off a
`run_command` as a background task and goes idle without waiting for it.
`Conversation.wait_for_wakeup()` is an unimplemented stub on the Local harness connection
(always returns False regardless of pending state), so the agent polls for progress
itself — gated on that orphaned-tool signal, so a normal turn takes the branch zero times.

The poll loop is bounded by a FRACTION of the turn's `timeout`, not by `timeout` itself: a
check against the identical value races the `ThreadedWatchdog` non-deterministically for
who fires first, while a smaller fraction is a strictly earlier, non-racing deadline whose
whole purpose is to win that race. 0.8 leaves the watchdog a fifth of the budget as margin
for this loop's own exit bookkeeping. Without the bound, a tool call spuriously left
ACTIVE with no real background job behind it finalized immediately and graded whatever the
agent had produced; bounding it only by a fixed cycle count disconnected from `timeout`
(120 × 5 s = 600 s, double the framework's default `turn_timeout: 300`) makes the graceful
path unreachable — the watchdog always wins, and the same spurious-orphan turn burns the
full turn timeout before crashing with zero criteria evaluated.

The cycle cap (120 × 5 s) bounds the wait only when a task sets no timeout at all. With
one, the deadline alone bounds it, so a never-ending command (a dev server, an unanswered
prompt) can idle up to 80% of the turn, but a slow job gets the time the task author
budgeted for it. Applying the cap under a timeout as well force-closed real solvers and
simulations at 10 minutes: on the SkillsBench Gemini 4-arm campaign it ended 22 of 348
rows, 4 of which had passed with the deadline alone (an exam-scheduling MIP solve that
passed at 1211 s among them). It is deliberately not
"break after N consecutive empty polls": `receive_steps()` returns identically empty
whether a backgrounded job is still running or will never resolve, and there is no signal
that tells the two apart except waiting. A count small enough to matter would abort real
slow jobs (confirmed cases needed up to ~60 consecutive 5 s empty polls before
succeeding); one large enough to be safe barely improves on a flat cap.

`has_orphaned_tool_call` is an ALLOWLIST on ACTIVE, not a denylist on "not yet closed".
`StepStatus` also has WAITING_FOR_USER (the harness blocked on a question no one will
answer in a headless eval), CANCELED and UNKNOWN — none of which the closed set ever marks
done, and none of which the poll loop should wait out, since they will never become DONE
on their own.

It is also an allowlist on the TOOL: only a `run_command` can be backgrounded. Any other
tool left ACTIVE never resolved in practice: an `edit_file` on the read-only skill mount,
a `view_file` paged at a large `content_offset`, an `invoke_subagent`. In a 370-task
SkillSpec run, 12 of 21 turns that polled to the deadline were waiting on one of those,
after the model had already finished. `finalize` force-closes them as unresolved.

## Antigravity tool allowlist

`allowed_tools` / `disallowed_tools` map onto the harness's builtin toolset
(`CapabilitiesConfig.enabled_tools` / `disabled_tools`) through
`_CLAUDE_TO_ANTIGRAVITY_TOOL_MAP`, so an experiment's allowlist confines Antigravity the
way it confines Claude Code. Without it Antigravity ran with every builtin, including
`invoke_subagent` and `search_web`, under a list that gave Claude Code neither. `Skill` and
`TodoWrite` have no builtin (skills load through `skills_paths`) and are skipped. `finish`
and `schedule` stay on under any allowlist: `finish` returns structured output, and
`schedule` is the timer the model sleeps on while a backgrounded `run_command` finishes.
Without `schedule`, Gemini re-checks the background task every few seconds and each check
is a model call against `max_turns`: on the SkillsBench Gemini 4-arm campaign mean turns
rose 36.8 → 50.2 and max-turn rows 4 → 16 on the same 110 rows, and the skill arms were hit
2-3x harder than baseline. With `schedule` on they came back to 35.4 and 1.

An allowlist only narrows the harness's default toolset (`BuiltinTools.default()`). `Glob`,
`Grep` and `LS` map to `find_file`, `search_directory` and `list_directory`, which the
harness ships off, so an allowlist naming them leaves them off. Turned on, Gemini used them
in place of shell scripts (1,429 calls in 333 of 348 SkillsBench rows, none before), often
one search per turn.

`invoke_subagent` also stays on under any allowlist, because the harness builds its system
prompt from the toolset: with the subagent tool off it drops the whole subagents section
(4,801 → 2,783 characters), and with it the prompt's only "you do NOT need to poll ... you
will be notified" guidance. With it on, the system prompt is byte-identical to 0.12.9's.
The section alone does not stop Gemini polling a long job with status checks: in a 48-row
SkillsBench A/B it made 13.4 checks per row with the section and 13.7 without (8.5 on
0.12.9). The tool descriptions are identical either way, and
`enable_subagents` alone does not restore the section. Subagents the tool lists withhold
(no `Task`) are denied by policy at `invoke_subagent` instead, which covers both the
built-in `research` subagent and one the model defines with `define_subagent`; both get
`search_web` regardless of the parent's toolset, and a parent policy on `search_web` does
not reach a model-defined one. The SDK takes an allowlist OR a denylist, so with both set
the denied tools are removed from the allowlist, except the always-enabled ones.

SDK 0.1.24 renamed `start_subagent` to `invoke_subagent` (the old name is a deprecated
alias) and added `run_workflow`, which runs a script of subagents and is in the default
toolset. The SDK treats subagents as off only when both tools are off. So withheld
subagents also turn `run_workflow` off and deny it by policy: a denylist of only `Task`
otherwise left it on, and a model could start subagents through it. `run_workflow` also
records as `Task`, so a criterion that counts subagents sees both calls. A tool list that
names `start_subagent` is read as `invoke_subagent`, not dropped.

## Antigravity non-interactive commands

`run_command` runs in a real terminal: a command that blocks becomes a background task the
model can check on and type into. A command that stops to ask (`npx` installing a missing
package, git credentials, an apt/pip confirmation, a pager) and that the model then leaves
behind keeps the turn waiting on a prompt no one answers. `_NONINTERACTIVE_ENV`
(`CI`, `npm_config_yes`, `GIT_TERMINAL_PROMPT=0`, `DEBIAN_FRONTEND`, `PIP_NO_INPUT`,
`PAGER`/`GIT_PAGER=cat`) rides the per-agent `env` seam, each variable only where the
environment does not already set it, so those commands answer themselves or fail fast. It
cannot close the terminal: a bare `read` or a server still runs until the poll deadline.

## The receive_steps re-entrancy window

`receive_steps()` is two nested async generators: the public one delegates to the
connection layer, which guards re-entrancy with a flag cleared only in its OWN `finally`.
`aclosing` closes the outer generator deterministically, but a `GeneratorExit` thrown into
a delegating generator does not synchronously propagate into the inner one it was
mid-iterating — confirmed live: the inner `finally` ran only after the outer's frame
unwound AND the loop processed the abandoned generator's finalizer, i.e. on a LATER event
loop turn. So a cooperative-stop `break` can leave the connection "receiving" for a short
bounded window, and the next `receive_steps()` call raises `RuntimeError` inside it.
Retrying with `asyncio.sleep(0)` gives the already-scheduled finalizer a turn, mirroring
the SDK's own handling of this exact error in `Conversation.send()`. Retrying is preferred
over the SDK's `wait_for_idle()` fallback, which discards steps already queued and would
silently drop real content.

## Why the tool-call id falls back the way it does

`call.id` is typed optional, and the fallback must be BOTH stable across a step's own
ACTIVE → DONE re-emissions — so an id-less call's DONE step closes the SAME id its ACTIVE
step opened, rather than minting a fresh one from an already-advanced counter and
stranding the ACTIVE entry as a permanent orphan that stalls the poll loop for its full
budget — AND unique across trajectories, since a sub-agent trajectory can reuse the same
low `step_index` values as the main one. It mirrors the SDK's own
`trajectory_id:step_index` scheme rather than inventing a separate one; the call index
further disambiguates multiple id-less calls within one step, which the SDK's scheme does
not.

## Why only a RESOLVED tool is timed

On Codex, when both SDK stamps are present ``timestamp`` becomes the tool's own START
rather than the completion instant, which would place the call after its own execution.
Ordering is unaffected either way: ``TurnRecord.commands`` is sorted on
``sequence_number``, not on ``timestamp``.

An orphan force-closed by the end-of-turn sweep was never observed finishing, so the
instant the sweep runs is not a completion. Stamping it manufactures both an
`execution_completed_at` and the `duration_ms` derived from it, and the pair then reads as
a measured span that the central subtraction takes back out of a generation window it
never occupied. `execution_started_at` IS kept: the harness really did emit that start,
and one bound alone forms no span. Unknown status and unknown duration are one fact
(CE058) — claude-code's `_finalize_commands` leaves the same field `None` for the same
reason, rather than coercing it to `0.0`, which put an invented measurement on both sides
of `avg_command_time_ms`.

## Tool-name and argument normalization

Every criterion is written against the canonical (Claude) vocabulary, so each harness maps
its native tool names and per-tool argument keys onto it. Without the map a
`command_executed` with `tool_name: Bash` matches NOTHING on that harness, and the
shell-aware `parameters["command"]` extraction in `criteria/command_executed.py` degrades
to raw-JSON matching — so the same task scores differently per harness. Unknown names pass
through unchanged.

Four cases are worth knowing:

- **OpenCode's tool set varies by MODEL within the one harness.** A live 174-task run
  showed DeepSeek using `write`/`edit` 199 times and `apply_patch` 0, while GPT-5.6 used
  `apply_patch` 120 times and `write`/`edit` 0. Unmapped, every `tool_name: Write` / `Edit`
  criterion scores 0 on a GPT-family model that edited the file correctly.
- **OpenCode has MOVED its file-path key.** A live capture emitted `filePath` while the
  tool schemas registered by the installed CLI read `path`. Both spellings are mapped, so
  telemetry stays canonical across the CLI versions a run might use; neither collides with
  a legitimate parameter of those tools.
- **Pi's search tool is `find`** (glob-by-pattern), not `glob`; there is no `glob` tool in
  its built-in set, so mapping `find` to the canonical `Glob` is what keeps
  `command_executed` and `commands_efficiency` comparable.
- **Delegate's host maps most names itself, but not `LoadSkill`.** `delegate-stdio` reports
  `ReadFile` as `Read` and `ExecuteSkillApi` as `Skill`, so `DelegateAgent` maps only
  `LoadSkill {name}` to `Skill {skill}`; without it `skill_triggered` never sees a Delegate skill
  load. The rename is keyed by the host's name: keyed by `Skill`, it would also turn
  ExecuteSkillApi's `name`, an API call, into a skill engagement.

Antigravity additionally strips the result payload out of a tool call's arguments: the
harness folds result fields into the same `args` dict at DONE. Beyond a static key list,
any key that FIRST appears at DONE is treated as a result — which matters because
`skill_triggered` substring-searches every parameter value, so a leaked result could
false-positive.

## Codex runs full-access on every permission mode

`coder_eval` owns the isolation boundary either way — a docker container or an ephemeral
per-task tempdir — so Codex's own in-process OS sandbox is redundant. Worse, it actively
breaks on the paths the harness relies on: inside the container Landlock is unavailable,
on constrained CI agents the bwrap re-exec is denied, and on Windows there is no OS
sandbox at all. In each case a read-only or workspace-write run fails its writes silently
and scores 0 with no loud error. Dropping to full-access matches claude-code and
Antigravity, which run with no in-agent OS sandbox; it also keeps network on, so tool
installs work without extra sandbox config.

The consequence is stated loudly at `start()` for EVERY mode, not just
`bypassPermissions`, so operators are not misled that plan/acceptEdits/default confine
Codex — none of them do. Adversarial or untrusted evals belong on the docker driver; the
tempdir/host driver is a working directory, not a confinement boundary.

Approval mode is `deny_all` on every permission mode too. The SDK offers only two:
`auto_review`, which puts a SERVER-SIDE reviewer in the loop that can spuriously return
"declined" under gateway load — files silently not written, a failure mode Claude has no
analog for, since its Write/Edit permissions are decided client-side — and `deny_all`,
which despite the name means "run autonomously, never prompt, no reviewer": in-sandbox
operations execute directly and only escalations BEYOND the sandbox are refused. An eval
harness never wants a reviewer that can flake.

## Codex login-shell PATH restoration

Codex issues every shell command through a LOGIN shell — `bash -lc` on Linux, `zsh -lc` on
macOS. A login shell re-sources the system profile chain (`/etc/profile`,
`/etc/zprofile`'s path_helper), which unconditionally RESETS PATH and silently drops the
mock-CLI prepend passed through the app-server environment, so bare commands resolve to
the REAL CLIs — real-tenant contamination.

The per-user dotfiles are sourced AFTER that chain, so a generated per-task HOME gets the
last word and re-prepends the mock dirs. Per-task rather than the user's real dotfiles so
parallel tasks with different mocks cannot collide. zsh selects its dotfiles by `ZDOTDIR`
rather than `HOME`, which is why both are pointed at the generated dir, and why all three
zsh files re-prepend: `/etc/zprofile` resets PATH BETWEEN `.zshenv` and `.zprofile`, and a
sourced user file may reset it again — a duplicate PATH entry is harmless, a lost prepend
is contamination.

The env `HOME` exists ONLY so bash selects the generated file; the profile's first act is
to export the ORIGINAL home back, so git, npm and every `$HOME`-relative reference keep
working. Codex state (auth, rollout sessions) is pinned separately via `CODEX_HOME`, which
is created first because the binary hard-errors on an explicitly set path that does not
exist — hosts that auth via `CODEX_API_KEY` never ran `codex login`.

`.bash_profile` mimics bash's first-found chain; the `.profile` twin sources only
`.profile`, since the bash-specific files may contain bashisms a POSIX shell would choke
on. **Known residual gap:** a NESTED bash/sh login shell inside a command re-reads the real
profiles and loses the prepend again. Nested zsh keeps it, because `ZDOTDIR` stays
exported. No-op on Windows, where Codex shells through PowerShell (`-NoProfile`) or
`cmd /c`, neither of which re-sources a profile chain.

## Codex custom provider on the app-server

With `CODEX_BASE_URL` set, openai-codex 0.167.0-0.167.2 rejects every turn with JSON-RPC
`-32600 "This chat uses custom, but your current provider is openai"` when only the thread
names the custom provider. The check is in the bundled `openai-codex-cli-bin` binary; the
Python SDK surface (`CodexConfig.config_overrides`) is identical from 0.155.1 to 0.169.0.
An offline probe against a local stub showed thread-only routing works on 0.156.1, 0.168.0
and 0.169.0 and fails on 0.167.2; app-server plus thread works on all of them.

`_custom_provider()` builds the provider once. The thread options embed it, and `start()`
passes it to the app-server as two `--config` overrides (`model_provider` and the
`model_providers.custom` inline table). Both seams select the provider: the thread seam is
the path that every other binary version accepts, and both read the one helper, so they
cannot disagree. The TOML value is written with `tomli_w`, a runtime dependency, with quoted
keys, so `api-version` needs no bare-key rules and `"`, `\`, control characters and U+007F
are escaped. `json.dumps` is not valid TOML for U+007F or surrogate escapes. The
`_TomlValue` alias admits only string leaves, because `_toml_inline` renders only those.

The base URL is on the app-server command line. It is not a secret and also travels in the
thread-start payload; the key stays in the env (`env_key`). A credential embedded in the URL
or a URL that does not parse fails `start()` with a non-retryable `AgentConfigError`
before the app-server spawns, because the URL would go on its command line (visible in
`ps` and `/proc/<pid>/cmdline`). The message names the variable, never the value. A warning
was rejected: it leaves the credential on argv. CI runs only the lock-pinned binary,
so a binary bump needs a manual live check: a fresh venv per version built with
`uv pip install --no-config` (without it the repo's `[tool.uv]` override pins cli-bin
0.156.1 for every version), then `tests/test_codex_provider_binary.py` and one real turn.

## Reaping the CLI harnesses

`opencode run` leaves a local server child alive after the CLI exits, and it INHERITS the
stdout pipe — so EOF never arrives on its own, `readline()` would block to the turn
deadline, and signalling only the CLI pid orphans the child. Each invocation therefore runs
in its own session, so its pgid is the CLI's pid and the group holds only what that
invocation spawned; each read races against process exit, and a bounded drain collects the
tail. Sessions are persisted on disk, so killing a turn's server does not lose `--session`
continuity.

**The process group is NOT all that an invocation spawned.** The assumption above holds for
`opencode run`, but grok 1.0.112 runs each `run_terminal_command` as
`/bin/bash -O extglob -c ... __grok_user_cmd` in its OWN session. `killpg` of the CLI's
group cannot reach that shell, and when the CLI dies the shell and its children (a
`sleep 300`, a dev server) are reparented to PID 1 and keep running in the sandbox cwd.
They can write the files that the criteria grade, and race a retry's second CLI. A live
`smoke_task_timeout` run under the tempdir driver showed this.

So Grok Build calls `_cli_harness.kill_descendants(pid)` BEFORE it signals the CLI, in
`kill()`, `kill_sync()` and `_reap_orphaned_cli()`. `kill()` runs it in a thread, because
without `/proc` it runs `ps`, which must not block the event loop that other tasks share;
`_reap_orphaned_cli()` stays synchronous for the cancellation reason below. A process
table that cannot be read (no `/proc`, `ps` missing or failed) logs one warning per
process, because an empty table silently turns the reaping off. It walks the `ppid` links of a process
table (`/proc` on Linux, `ps -A -o pid=,ppid=,pgid=` elsewhere; no new dependency, and the
slim docker image has `/proc` but no `procps`), SIGSTOPs each new descendant in rounds until
no new one appears, then SIGKILLs every group they are in and every pid. The freeze stops a
descendant from forking a child that escapes the snapshot. The order matters: once the CLI
exits, its children are reparented and the `ppid` link that finds them is gone. The CLI's
own group is spared so `kill()` can still give the CLI its SIGTERM grace.

Known gap: when the CLI exits BY ITSELF, a process its tool shell left running in another
session (`server &`) is already detached and is not found. Under `driver: docker` the
container removes it. `PR_SET_CHILD_SUBREAPER` would close the gap on Linux only, and only on
a dedicated launcher process, because the coder-eval process itself must not adopt unknown
children; it is tracked in `.claude/harness-candidates.md`.

A turn's pgid is swept and forgotten as soon as the turn ends, a clean exit included. A
straggler in the group keeps the pgid from being reused; an empty group's id can be reused
by an unrelated process, so a pgid kept for a later `stop()` could SIGKILL it. Pi and
OpenCode still keep the old pattern, and nobody has checked whether their tool shells call
`setsid`.

stderr is drained CONCURRENTLY from the moment the CLI starts. Reading it only after exit
deadlocks the pair: a child that fills the ~64 KiB stderr pipe blocks on write, stops
emitting stdout, and never exits, so the turn hangs to its deadline. `docker_runner` dodges
this by merging stderr into stdout; here that would corrupt the nd-JSON, so stderr gets its
own reader.

`_reap_orphaned_cli` is not merely a leak guard. Two exits reach `communicate`'s `finally`
with the child ALIVE — the `except Exception` crash and an external cancellation — and
neither passes through the graceful `kill()`. `AgentCrashError` is RETRIED, so attempt 2
would spawn a SECOND CLI against the same sandbox and session while attempt 1 is still
editing the files the criteria are about to score, and whichever writer won would decide
the task's result. It is deliberately synchronous: it runs while a `CancelledError` is
propagating, where any await can itself be cut short. `docker_runner` kills its container
from `finally` for the same reason.

The single-line read limit is raised because one nd-JSON event can carry a whole tool
result, which blows past `StreamReader`'s default 64 KiB cap and raises `ValueError`
mid-stream, killing the read loop.

Pi keeps its session dir across `kill()` and removes it only in `stop()`: the
orchestrator's mid-turn backstop calls `kill()`, and dropping the dir there would break
resume across a retried turn. `_cleanup` always calls `stop()` after any `kill()`, so the
tempdir is still reclaimed.

The teardown constants (`TERM_GRACE_SECONDS`, `SIGKILL`, `DRAIN_SECONDS`), the
`RESULT_STATUS` tri-state map and `coerce_token_count` live once in
`agents/_cli_harness.py`, shared by Pi, OpenCode and Grok Build. `kill_descendants` lives
there too, used by Grok Build only so far. The subprocess turn loop
itself is still copied per harness: the `SubprocessJsonlAgent` hoist is a tracked
follow-up on its own branch, and a parallel extraction would conflict with it. The shared
plugin→skills resolver lives in `agents/_skills.py`, and `STDOUT_LINE_LIMIT_BYTES`, which
IS canonical, is imported.

## The system_prompt_semantics marker

Each adapter declares how it treats `agent.system_prompt`: `append` (claude-code's
`claude_code` preset, Codex's `developer_instructions`, Antigravity's
`TemplatedSystemInstructions`, Pi's `--append-system-prompt`), `replace` (a claude-code
judge sub-agent, where the configured prompt IS the entire system prompt), or `unknown`
(OpenCode, which has no CLI knob at all).

It is recorded per run because runs from BEFORE the marker existed did not share one
regime: claude-code used replace-on-set / empty-on-unset, and Codex silently DROPPED the
field. **A trend dashboard must not pool scores across that boundary**, and an absent
marker reads as a pre-marker run — which is why every adapter spreads the base
`get_environment_info()` first rather than emitting the marker conditionally (CE046).

claude-code's is the only one derived per config rather than fixed, so it is computed
from the resolved prompt value and never recomputed independently — the persisted regime
cannot disagree with what was sent.

## A system prompt too large for argv

The SDK sends `system_prompt` to the CLI as ONE argv string (`--system-prompt` or
`--append-system-prompt`). Linux refuses any single argv string over `MAX_ARG_STRLEN`
(32 pages, 131072 bytes) with `OSError: [Errno 7] Argument list too long`, so a task whose
simulator persona or judge prompt passed that size could not start on a Linux runner.
macOS has no per-string cap, so the same task ran locally. Seen on a 453 KB and a 172 KB
simulator persona.

Over `MAX_INLINE_SYSTEM_PROMPT_BYTES` (100 000 UTF-8 bytes, well under the cap) the
prompt goes by file instead, through paths the pinned SDK and CLI support: replace mode
sends the SDK's own `SystemPromptFile` (`--system-prompt-file`); append mode keeps the
`claude_code` preset WITHOUT `append` (so `exclude_dynamic_sections` still reaches the
initialize request) and passes `--append-system-prompt-file` through `extra_args`, which
the SDK has no typed field for. `extra_args` is framework-owned, so no `sdk_options`
value can collide with it.

The file lives in a `mkdtemp` dir outside the workspace and the run dir, and is removed in
`communicate`'s `finally`, so it exists only while its own turn runs. A per-agent lifetime
would leave a simulator persona on disk while the coding agent's turn runs in dialog mode.
A 0700 dir is also less exposed than argv, which `ps` shows to every local user. Below the
threshold nothing changes. The run records the delivery as
`environment_info.system_prompt_delivery: "file"`, and `sdk_options` holds the file
shape, not the text, so the report's System Prompt preview row is absent for such runs.

## Skills, per harness

A `plugins:` entry is a Claude-plugin root, and only the SKILLS half of it is honored
anywhere — a plugin's agents, hooks, commands and MCP servers have no equivalent outside
claude-code and are dropped. The manifest's `skills` field is read rather than `skills/`
being hardcoded, so a plugin that relocates its skills keeps working.

- **OpenCode** maps each root to `skills.paths` via `OPENCODE_CONFIG_CONTENT`, which the
  CLI merges as a final local-scope layer. That was chosen over writing
  `<sandbox>/.opencode/skills/` because it writes nothing into the sandbox that is later
  preserved as a run artifact and inspected by file criteria, and does not depend on how
  the CLI resolves a project root from `--dir`. Verified orthogonal to `--pure`, which
  skips external *plugins*, not configured skill paths. An inherited value is appended to
  rather than clobbered, since the host may legitimately configure OpenCode the same way.
- **Pi** passes each as `--skill <dir>`.
- **Codex** copies each skill dir into `.agents/skills/`, which the CLI auto-discovers from
  the working directory upward. Copies, not symlinks, for two reasons that compound. Codex
  resolves a symlinked skill to its source, finds the plugin manifest there and lists the
  skill as `<plugin>:<skill>`; models sometimes turn that into the nonexistent path
  `.agents/skills/<plugin>/<skill>/SKILL.md`. The search that follows (`rg --files`,
  `find`) skips symlinks and returns nothing, so the agent works without the skill. The
  copies are made before each turn and removed after it, the same concern that kept
  OpenCode out of the sandbox: criteria and run artifacts must see only what the agent
  left. Skill dirs the workspace already has are never touched.
- **Antigravity** takes search paths natively via `skills_paths` — but those only drive
  DISCOVERY. The file-tool allowlist is `workspaces` alone, so the skill roots must appear
  there too, or the agent discovers a skill and every read of its `SKILL.md` is denied as
  out-of-workspace.

A bare skills directory is used as-is only when the root declares no `skills/` subdir.
That is deliberately not a fallback for a root that HAS one: `skills.paths` is scanned
recursively and a repo root can contain self-referential symlinks (`UiPath/skills` has
`plugins/uipath -> ..`), which resolves skills through an arbitrary path and silently drops
duplicate names.

Every way this can come up empty is logged loudly — an unresolved env var, a missing dir,
a root with no `<name>/SKILL.md` under it. A plugin whose skills never reach the agent
still *looks* like a normal run, which is precisely the failure the logging closes: the
run measures the model WITHOUT the skill under test.

## Why the registry rejects a re-registration

Re-registering the SAME classes is legitimate (an idempotent built-in reload). Re-
registering a kind with a DIFFERENT implementation is a silent shadow: which agent runs
would depend on entry-point discovery order, which is not stable across environments — a
reproducibility hole. Two plugins must not claim the same `agent.type`.

The registry is keyed by the kind STRING so a built-in `AgentKind` member and a
plugin-supplied raw string collide on one key (`AgentKind` is a `StrEnum`), which is what
lets a plugin register a brand-new kind that is not an enum member. Its imports are
`TYPE_CHECKING`-only so it imports nothing from `coder_eval` at runtime, keeping the edge
one-way — the plugin loader and the models layer import the registry, never the reverse.
`create_agent` deliberately does not import `coder_eval.plugins` itself for the same
reason; callers reach a config through `parse_agent_config`, which loads them.

## The threaded watchdog

`asyncio.wait_for` is not enough for these harnesses: the Claude SDK wraps its subprocess
in anyio cancel scopes that suppress `asyncio.CancelledError`, so cooperative cancellation
does not reliably stop a stuck CLI, and a blocking SDK call lands a cancel only at an await
point. A `threading.Timer` on a daemon OS thread fires even when the event loop is starved
or stuck on subprocess I/O.

SIGKILL is what actually releases stdout/stdin and unblocks the anyio readers so the async
generator unwinds. claude-code therefore pre-constructs its transport when a timeout is
set — the SDK's default path creates it internally and never exposes the subprocess
handle. That handle is captured in the watchdog CLOSURE rather than read from the agent,
so a stale watchdog from an earlier turn cannot kill a later turn's subprocess.

Timeout detection checks both the watchdog flag AND the wall clock: the flag-only check
races the watchdog, misreporting a timeout as a generic error when the handler is entered
just before the flag flips. On the happy path only the flag is trusted, so a wall-clock
drift during post-loop cleanup cannot reclassify a successful turn as a timeout.

`kill_sync` runs on the watchdog thread and must not await. Antigravity's cancel and
disconnect are async-only, so its hook only records intent — the genuine teardown happens
via the asyncio-task cancel the watchdog also delivers and the subsequent exit-stack close.

## Pi

`agent_start` can appear MORE THAN ONCE per invocation, because Pi auto-retries a
transient provider error internally — so `agent_end` (which carries `willRetry`) is NOT
terminal. `agent_settled`, or stdout EOF, is; emitting the single `AgentEndEvent` on the
first `agent_end` would cut the turn off mid-retry.

That retry loop is also why `on_turn_start` closes a dangling `TurnStartEvent` before
opening the next one. A generation aborted mid-turn — a provider error before the
assistant message completed, the defining `willRetry` case — otherwise leaves the stream
carrying N starts and N-1 ends, breaking the one-pair-per-inner-turn contract renderers
depend on. `finalize` closes only the LAST open turn, so it cannot cover this.

The session id is sanitized because dataset-row tasks have path-shaped ids
(`suite/row_3`, set in `task_loader`) and Pi derives its session file from the id under
`--session-dir` — so a raw `/` resolves to a non-existent subdir and fails the row before
any work is done.

## Grok Build

**Why `streaming-json`, not `streaming-messages-json`.** The second format is
Claude-shaped, but it drops `reasoning_tokens`, reports an unknown cost as `0.0`, and
serializes tool results as raw JSON with byte arrays. `streaming-json` keeps every token
bucket, and its `end` line has no cost unless the server stamps a complete one.

**Tool calls arrive after their own `usage`.** For each model response the order is
`text*` → `usage` → `tool_call*` → `tool_call_update*`. So `usage` closes the generation,
and the `tool_call` lines that follow attach to that message (`tool_use_ids` and a
`tool_use` block). Only `text`/`thought` after a closed `usage` opens a new generation. A
`usage` with nothing before it opens and closes one generation.

**Sub-agent attribution.** Sub-agent generations and tool calls are interleaved in the
same stream with no parent tag. They are the lines seen while a `spawn_subagent` call is
open. With exactly one open, a generation gets `parent_tool_use_id` = that call id, emits
no turn events, and does not count as a main turn (the CLI's `num_turns` counts main
rounds only, and so does `--max-turns`). With two or more open, the generation is
unattributed: `parent_tool_use_id=None` and `generation_duration_ms=None`, so it does not
enter the main thread's tiling. If per-sub-agent cost matters later, ACP mode tags
sessions.

**A non-zero shell exit is a tool error.** grok marks `exit 3` as `completed` and puts the
code in `rawOutput.exit_code`. Claude's Bash marks it as an error, and criteria are
written against Claude's vocabulary. `rawOutput.output` is a byte array and is never read.

**`message_id` is synthesized** (`<turn_id>-msg-<n>`): the `chat_completions` stream has no
response id, and CE060 requires an identity per message.

**The generated `GROK_HOME`.** Each agent writes its own `config.toml` into a tempdir and
points `GROK_HOME` at it. The config turns off telemetry, auto-update, turn summaries,
title refresh, image/video tools and the `compat.*` scans of `~/.claude`, `~/.cursor` and
the Codex dirs. Without that, one prompt made extra model calls (one of them billed), and
the tool list and prompt were larger. Sessions, the leader socket and logs also live under
`GROK_HOME`, so concurrent tasks never share state. The directory is removed in `stop()`,
not in `kill()`, for the same reason as Pi's session dir. The key is never written: only
the NAME of its env var (`env_key`).

**`models.session_summary` stays unset.** The CLI then sends its title side-call to its
own default title model. On a custom endpoint that model does not exist, so the call gets
a 404: no spend and no usage drift. Pointing it at the endpoint's model would bill hidden
tokens.

**Why `--prompt-file`.** A prompt passed in argv is limited by the argv length, and a
prompt that starts with `-` reads as a flag. The prompt goes to a 0600 file in
`GROK_HOME`, with `--verbatim`.

**Sessions.** The first `communicate()` passes `-s <uuid>` (create), later ones `-r <uuid>`
(resume). `-s` on an id that exists fails, and `-r` on one that does not exist fails, so a
crashed first turn is detected by whether `$GROK_HOME/sessions/` holds the id.

**A Claude model is rejected at `start()`.** `experiments/default.yaml` sets
`model: claude-sonnet-4-6` at the default layer, and the merge keeps it when a higher
layer changes only `type`. A grok-build row with no model of its own would then send a
Claude id to a Grok endpoint and price Grok tokens at Claude rates. The check is in
`start()`, not in a config validator: the merge validates the layer-1-4 result BEFORE the
layer-5 `-D agent.model=` applies, so a validator would reject the documented fix. The
error is `AgentConfigError`, so it is not retried. The `reasoning_summary` check
(Responses only) is at `start()` for the same reason, and because it must see the
Bedrock auto-default: a task can set the summary while the CLI line sets
`-D agent.api_backend=responses`.

**The API backend default.** Unset `api_backend` is `responses` on a Bedrock host, and an
unset `reasoning_summary` is `none` whenever the backend there is `responses` (set or
defaulted, so the explicit form behaves like the default). Measured 2026-12-16 (grok 1.0.112, proxy logs):
Bedrock Chat Completions answers the turn after an image read with HTTP 400
(`messages[5].content[1]`, the image in the tool message), and returns no reasoning to
carry; Bedrock Responses read the image correctly, returned `encrypted_content` on 13/13
calls, and the CLI sends it back (`store: false`). `bedrock-runtime` accepts a summary, but
the CLI's own Mantle recipe needs `none`, and `none` only omits the field, so one rule
covers both hosts. Azure Foundry is excluded on purpose: its Responses API drops the image
in `function_call_output` silently (the model invented the text), rejects the CLI's default
summary with HTTP 400, and returns no reasoning item. So on Foundry Responses is worse than
Chat Completions, and `responses` there only warns (Foundry may fix it; an error would
block that). The rule is host-based because the backend's quality is per provider; an
explicit `api_backend` always wins.

**Where reasoning is counted.** The CLI copies the provider's usage onto each `usage`
line (`output_tokens` = the wire `completion_tokens` / `output_tokens`), and its `end`
line's `total_tokens` is CLI-derived (`input + cache_read + output`), so the stream cannot
arbitrate. The provider's own `total` (proxy logs) shows:

- Foundry Chat Completions: `total = in + out + reasoning` — reasoning OUTSIDE output.
- Bedrock Chat Completions, Bedrock Responses, Foundry Responses: `total = in + out` —
  INSIDE.
- xAI `api.x.ai` Chat Completions: inferred OUTSIDE (Foundry relays xAI's raw format;
  not probed).
- Unknown hosts: INSIDE, the OpenAI convention the CLI itself assumes.

So `_reasoning_in_output` is false only for `chat_completions` at an xAI-format endpoint
(`GrokEndpoint.XAI` or `.AZURE`). The host classes live once, in `GrokBuildAgentConfig.endpoint`
(models), so the fold rule, the Bedrock default and the key pairing cannot disagree.
Azure covers `openai`, `services.ai` and `cognitiveservices` under `azure.com|us|cn`: an
AIServices resource's portal endpoint is `<name>.cognitiveservices.azure.com`, and the first
regex, which knew only two forms, under-counted it (review finding A8).
No line-level rule works: Foundry chat has lines with output ≥ reasoning that are still
OUTSIDE. Only `reasoning > output` proves OUTSIDE, so it is a one-way guard: it switches
`adding_reasoning` on for the rest of the turn (lines and `end.usage`), warns once, and adds
the reasoning of the lines folded before it to `line_usage` as one amount. Without that
re-booking a turn with no `end.usage` (crash, timeout, incomplete usage) kept the
under-count, because only `end.usage` hid it. The amount is on no message, so the
collector's reconciliation row carries it and the bucket sum still equals `token_usage`.
The guard does not touch the token-shape warning latch: it once set it, which silenced
later coercion warnings in the turn. `reasoning_in_output` (the config prior) and
`adding_reasoning` (the live decision) are separate names so a reader cannot take the
mutable one for an endpoint fact. The state is per `communicate()`; turn 2 starts from the
prior again. Before this rule the fold always added, which booked a Bedrock run's output
70 % too high (1716 vs 1012 on the recorded fixture).

`api_backend` accepts only `chat_completions` and `responses`. The CLI's `messages`
backend was removed (delete before you guard): no endpoint serving Grok over it was
tested, the agent cannot send Anthropic's `x-api-key`, and its fold rule was a guess.

**Known key-to-host pairs only, on every driver.** `api_key_env` and `base_url` are both
task-authored (and, for `evaluate <run_dir>` / `--resume`, read from an untrusted record).
`GrokBuildAgentConfig.host_env_error(env)` is the one decision: allowed are the built-in
pairs in `GROK_KEY_ENDPOINTS` (`XAI_API_KEY` ↔ no `base_url` or `api.x.ai`,
`AWS_BEARER_TOKEN_BEDROCK` ↔ a Bedrock host, both https only; with no `base_url` only
`XAI_API_KEY`) and the exact `host:port=KEY_VAR` entries the operator lists in the host
variable `CODER_EVAL_GROK_ENDPOINTS` (`parse_grok_endpoints`, strict; a malformed value
refuses every pair). A bare listed host means https on port 443 only; an explicit
`host:port` entry also allows plain http on that port, because the operator typed the port.
The parse error names an entry by its position, never its text: an operator can paste a key
value in place of its variable name, and the message reaches task.json and run.json. Everything reads that one decision: `start()` (`_check_config`, on
the host for tempdir and in the container for docker), the batch dispatcher before any
driver starts (so a refused pair spins up no container), `required_env_names(env)` (the
docker forward and the harbor export), `egress_hosts(env)` (the `llm_only` allowlist) and
`api_key_target` (the regrade consent names the key and host, even a default-passthrough
name).

Why it is shaped like this (Odin review findings on PR #280, three HIGH, one root cause):
the previous fix only limited which variable docker FORWARDED. (1) A name already in
`DEFAULT_ENV_PASSTHROUGH` (`ANTHROPIC_API_KEY`, `AWS_BEARER_TOKEN_BEDROCK`, …) is in every
container anyway, and `egress_hosts` allowlisted the task's own `base_url`, so the key left
even under `llm_only`. (2) Under tempdir nothing was enforced: the CLI inherits the host
env, so any variable went to any host, and with no `base_url` a non-xAI `api_key_env` was
copied into `XAI_API_KEY` (that copy is gone). (3) Azure was a built-in family, so a task
could point at an attacker-owned `*.openai.azure.com` resource and receive
`AZURE_FOUNDRY_KEY`; anybody can create an Azure resource, so Azure is operator-listed only.
Bedrock stays built in because its hosts are AWS-owned and the token is AWS-scoped.

The operator variable is not a config field, so no task, variant, `-D` or record can set
it. `container_env(env)` returns it, so Docker passes it with an explicit value (`--env
NAME=value`, empty when unset; it holds only host and variable names) and a Harbor export
always declares it, so a task Dockerfile `ENV` cannot preset it, and an
`env_passthrough_extra` entry only forwards the host's value. This is not a boundary inside
the container: a task image can replace the agent code, and under `network: bridge` the
agent's tools can read every forwarded variable. The host-side forward and allowlist are
what hold. `_build_env` still passes the full host env to the CLI: the tool shells need a
normal environment, and under tempdir the agent can read the host env through its tools
anyway, so trimming the CLI's env would close nothing. The pairing check controls what the
CLI itself SENDS (`env_key` is the only variable it reads for auth).

**Max turns.** `--max-turns N` is the only cap. The CLI ends with `max_turns_reached`, an
`end` with `stopReason: max_turn_requests`, and exit code 1, which is not a crash. A
harness backstop would add a second path to `max_turns_exhausted` with a different count.

**Error lines are classified, and a rejected 4xx only here.** The CLI's `error` line holds
`Internal error: {json}` with `http_status` and sometimes `error_kind`. Without a
category every one was `agent_crash` and retried twice, and a Bedrock 400 or a spent
retry deadline only repeated itself. A 4xx the shared mapping leaves open (not 408/409/425,
which can be transient) maps to `agent_invalid_output` in the grok agent,
not in the shared `provider_error_category`: that function also classifies any exception
that carries a `status_code`, where an Anthropic 400 can mean billing ("credit balance is
too low").

**The two 300 s limits.** grok 1.0.112 has a per-chunk *idle timeout*
(`[models] inference_idle_timeout_secs`, default 300) that also applies before the first
byte: it abandons the request and sends it again, which restarts a slow generation from
zero. Its *headless retry deadline* (env `GROK_HEADLESS_RETRY_DEADLINE_SECS`, default 300;
no config key works) bounds the time until the model answers, across those retries, and
does not cut a stream that is already producing. A slow endpoint needs both raised, so
one field, `response_timeout`, sets both. It is a field and not derived from
`run_limits.turn_timeout` because the config is written in `start()`, before
`communicate()` gets the turn timeout.

## The sdk_options pass-through

`sdk_options` forwards SDK fields the framework does not model. Validation is an ALLOW rule —
a key must be a real SDK field AND not framework-owned — so the user-visible set is the
difference of the two. The denylist is explicit rather than derived, so the reason each key is
withheld stays next to the code.

What is withheld: anything `coder_eval` already owns as a typed field (setting it here would
silently shadow the typed one), anything transport- or lifecycle-critical, and anything
security-critical. Hooks, MCP servers, the permission-prompt tool, the tool callback and
sub-agent definitions all run BEFORE any allowed-tools gate — `agent_judge` forces
`setting_sources=[]` for exactly that reason, and letting `hooks` through would re-open the
hole. Session lifecycle is owned by the orchestrator's "advance the session id only on a clean
turn" logic. Budgeting overlaps the run limits the orchestrator enforces with explicit final
statuses, and two independent budget guards would disagree on counts. Telemetry is required to
recover per-emission output tokens around an upstream bug, so turning it off would silently
drop per-message accounting.

The classification is kept from failing open as the SDK grows: a test asserts EVERY field on
the SDK's options type is classified, either typed-mirrored or framework-owned, so a new SDK
release adding an unclassified field fails loudly instead of silently passing through.

## Delegate agent

`DelegateAgent` drives UiPath Autopilot's Delegate agent: reasoning in the UiPath backend, tools run
locally. It spawns the host from the public `@uipath/delegate-stdio` npm package
(`dist/delegate_stdio.mjs`), which pulls in `@uipath/delegate-sdk` and the interop binaries. The
package README is the wire-protocol SSOT. `agents/delegate/package.json` sets the floor at `1.203.0`, the
first release with the `auth` init option and the `usage` frame (UiPath/Autopilot#6656). The other frame
shapes were confirmed against a live `1.202.1` transcript; the frame builders in
`tests/_fixtures/golden_streams/delegate_fixtures.py` replay those shapes. (An earlier first-party
`delegate_host.mjs` wrapper is gone; see git history.)

**Auth goes to the host as the `auth` init option, not through its env.** `_env` reads the
`DELEGATE_*` name first, then the bare `AUTH_TOKEN` / `TENANT_ID` / `ORG_ID` / `ORG_SLUG` /
`TENANT_SLUG`. `DELEGATE_BACKEND_URL` → `backendUrl`, `DELEGATE_ENV` → `env`. We do not adopt the
host's own names (`ORG_LOGICAL_NAME`, `BACKEND_URL`, …): bare names collide with other tooling, and CI
secrets use the `DELEGATE_*` names. `_HOST_ENV_REMOVED` strips the host's names and the token from the
host env, because the agent's shells inherit it (token leak to code under test) and a stray
`BACKEND_URL` would reroute the host. A refresh source still writes the fresh token into the host's
own `process.env.AUTH_TOKEN`. `_INIT_CONFIG_ERROR_HINT` names our variables beside the host's message,
which names the host's own. `env=<slug>` without org/tenant
slugs fails init.

**`LLMGW_*` leaves the host env only when a token file is set.** Without a token file, the host's
`selectTokenSource` uses that S2S pair to refresh, so stripping it always would end refresh after an
hour. `_strip_redundant_gateway_creds` mirrors the host's lookup exactly
(`DELEGATE_AUTH_TOKEN_FILE ?? AUTH_TOKEN_FILE`, path-delimiter split, blanks ignored).

**Effort rides `sdk_options.effort`** — the same key as Claude Code, so one `-D` drives both.
`get_sdk_options()` returns the whole `init` dict (so the reports show Model and Effort), with
credentials redacted: `auth` → its field names, `backendUrl` → its host (`None` when `urlparse` cannot
parse the URL: the orchestrator reads it while it persists `task.json`, so a raise there would lose
the file and hide the original error). It is persisted in
`task.json`.

**`enableSkills` must be sent explicitly**: the host default is `false`, so `bundledSkillsPath` alone
loads nothing. `_resolve_bundled_skills_path` maps `<plugin.path>/skills` (first plugin wins), not the
shared `agents/_skills.py` resolver: the SDK wants ONE parent directory, not a list of skill dirs.

**`max_turns` stays client-side.** The host's `maxSteps` does not stop the turn (live: `maxSteps: 2`
ran 7 steps). The adapter counts calls from the event stream and abandons the host when call N+1
opens; `len(turnUsages)` from the `result` then replaces the estimate as `num_turns`.

**A call opens on its first text, or on its `usage` frame when it streams none — never on a tool
event.** The host streams a call's text, flushes the call's `usage` frame, then runs the call's
tools, and it runs a batched reply's tools one at a time: `tool_call`, `tool_result`, `tool_call`,
`tool_result`. The adapter once opened call N+1 when every open tool had returned. With that order
the open set empties after each tool, so every tool counted as a call: a downstream suite saw a turn
with 16 round-trips and 96 tool calls cut at `max_turns: 80`. Now a `thinking` or `message` event
opens a call unless the open call has already streamed text, and a `usage` frame opens one only for
a call that streamed none. A crossing call that streams text is cut at that text, before any of its
tools. A tool-only crossing call is cut at its own frame, and its first tool can start before the kill:
the host starts a call's tools right after the frame, and the stream gives no earlier boundary. A host
without `usage` frames counts only the calls that stream text; such a host is below the 1.203.0 floor,
which is also the first release that takes the `auth` init option.
Only `_TurnState.on_text` / `on_tool_event` / `on_usage_frame` / `on_result` write the count, so the rule
lives in one place. `on_result` compares the live count with `len(turnUsages)` and warns when they
differ: the order is read from the 1.203.1 host and SDK source, not from a live transcript, so a host
release that reorders the frames shows up in the logs instead of silently moving the cap.

**A cut turn keeps the usage of its finished calls.** A turn cut by `max_turns` or a stop gets no
`result`, so the adapter sums the per-round-trip `usage` frames; the `result`'s total replaces the sum
when it arrives. Ordering (from the host and SDK source, not a live transcript): call N's `usage` frame
precedes every tool event of call N. A crossing call that streams text is cut at that text, so its usage
is dropped; a tool-only crossing call is cut at its own frame, so its usage is booked. The adapter warns
when a cut turn had finished calls but no usage.

**One `AssistantMessage` per `communicate()`.** `isStepStart` and `turnUsages` would allow a
per-round-trip split; today `isStepStart` only merges streamed deltas. `close_window` opens the one
window at turn start, so head and tail measure ~0.

**Host error frames carry optional `statusCode` and `code`.** The adapter maps those
provider-owned fields to a retry category and preserves the original diagnostic message.
Old hosts without those fields produce ordinary retryable crashes. Business text and
HTML do not control retry policy. A session conflict may drop the session only before
any question has completed; later questions keep all earlier context.

Not ported: stall-timeout+resend and the S2S token-file refresher. Port them when the need shows.

**No crash reason carries the stderr tail.** Categorization matches substrings of the reason, and the
tail holds incidental text (the sandbox path, so the task id). In build 13599116 "guardrail" in a task
path turned a transient error into non-retryable `AGENT_INVALID_OUTPUT`. `_log_stderr_tail` logs the
tail at WARNING instead.

**Only an init error that a retry cannot fix is non-retryable.** `AgentConfigError` only on
`_INIT_CONFIG_ERROR_MARKERS` (auth missing/rejected, missing slugs, unknown env) or on a whole-word
401/403. A bare `"401"` substring also matched ports and GUIDs, such as `127.0.0.1:54013`, and ended a
transient failure with no retry. Any other init error and the 60 s init deadline raise a retryable
`AgentCrashError`. The shared categorizer matches status codes as whole words too
(`errors/categorization.py::_mentions_status`): the `AgentCrashError` goes through `categorize_error`,
whose raw `"401"` substring made the same port and GUID cases a non-retryable auth error. A mid-run
respawn keeps the same classification: it once made every `AgentConfigError` retryable, so an expired
token ended the task at `start()` but was retried later.

**Clear the process handle on every path that leaves the host dead or dying** — EOF, `error` frame,
timeout (pre-check AND mid-`wait_for`), stop, `max_turns`. A shipped bug left it set after a mid-read
timeout, so the next turn reused a host with a `send` in flight
(`test_timeout_elapsing_mid_read_still_raises_turn_timeout_error` pins it). `_force_kill_host` clears
the handle before its reap. The adapter never reuses a host after a failed `send`, so no late event
leaks into the retry.

**Registered unconditionally**, like `codex`/`antigravity`; its extra is empty. Node and
`@uipath/delegate-stdio` are the real prerequisite, resolved lazily in `start()`.

**Host resolution: `DELEGATE_STDIO_PATH`, then local installs, then a global one.** Local means
the cwd, its ancestors and `agents/delegate/`; a local install wins, as in Node. A global install
is found through the package's `delegate-stdio` bin shim on `PATH`, not `npm root -g`, so the
resolver runs no npm subprocess. On POSIX the shim is a symlink to the bundle. On Windows it is a
`.cmd` file beside the prefix's `node_modules`. We never execute the `.cmd`: that would make
`cmd.exe` parse the arguments again. The home probe and `DELEGATE_SDK_NODE_MODULES` are gone. The
global search covers "install once, run from anywhere", and the root override only repeated the
path override. The explicit path stays for CI: a source build has no install root, and an install
in a temporary directory for each run keeps the runs on a shared host on their own versions.

**Windows path length**: an install root that pushes the interop binary path past 260 characters makes
the spawn fail with `ENOENT`. The docs tell users to install into a short path.

### Delegate agent pricing

Delegate-served models are keyed under the SDK's own hyphenated ids (e.g. `gpt-5-6-terra`) in
`pricing.py`'s `_PRICING` — DISTINCT keys from the dotted ids (`gpt-5.6-terra`) the claude-code/codex
harnesses use for the same physical models, because the Delegate backend echoes underscored ids
(`_` -> `-` only, never `.` -> `-`) and nothing normalizes one id family to the other. A model reachable
only through Delegate needs its own row here or `total_cost_usd` silently reports `None`. Several of
these models implicitly cache prefixes (no separate cache-write fee), so their `cache_write_per_mtok` is
`0.0` rather than mirroring input like most rows above them. Rates copied from the UiPath-only sibling
plugin's own `pricing.py`, whose own module docstring documents the same rationale.

Two things in `_DELEGATE_PRICING` look like copy errors on a skim and are not — a code review flagged
both before this line existed to point at.

`gpt-5-4` / `gpt-5-5` set `cache_write_per_mtok` equal to their OUTPUT rate (15.0 / 30.0), not a fraction
of input like every other row in the block. That is a real, documented OpenAI billing fact for these two
generations — cache writes billed at the full output rate — and their dotted twins in the main `_PRICING`
table (`gpt-5.4`, `gpt-5.5`) use the identical convention, so this is internally consistent; the numbers
are simply large. Only `gpt-5-6` introduced the cheaper 1.25x-input write convention this file's other
`gpt-5-6-*` rows use.

`gpt-5-6-sol` (5.0/30.0 here) genuinely differs from its dotted twin `gpt-5.6-sol` (4.0/20.0 in the main
table): a 2026-07-30 price cut was applied to the framework's dotted table for `terra`/`luna` and never
mirrored back into this hyphenated one (the UiPath-only sibling's own `pricing.py` carries the identical
un-mirrored gap, with the same caveat comment). The two tables can price the SAME physical model
differently until someone reconciles them — a known, pre-existing state, not something this port
introduced or should silently "fix" by picking one number over the other.

### Delegate agent golden-master coverage

`tests/_fixtures/golden_streams/delegate_fixtures.py` scripts the host's stdout frames for six
scenarios: a tool call, a `max_turns` cut, an `error`-frame crash, an orphaned tool, a tool-only call
that crosses the cap, and a batched reply whose tools run one at a time. The `event`,
`result` and `error` frames mirror the live `1.202.1` transcript. The `usage` frame and the `result`
fields new in `1.203.0` follow the host source of UiPath/Autopilot#6656 (`src/usage.ts` and
`handleSend`): every usage object carries all four buckets with `input_tokens` exclusive of cache,
the frames flush before each event and before the `result` or `error`, and `result.usage` is the sum
of `turnUsages`. No live `1.203.0` transcript has been compared yet. If one differs, change the
builders and regenerate the snapshots with `GOLDEN_REGEN=1`.
