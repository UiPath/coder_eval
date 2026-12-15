# Run-Limit Parity

One task file, run on any harness, must be the same task. `run_limits.max_turns`
was the field that broke that promise hardest: Claude Code enforced it, and Codex and
Antigravity accepted it and never read it, so `max_turns: 6` ran capped on one
backend and unbounded on the other two.

This page is the contract for what each run limit means per harness, plus the shared
`agent` fields whose meaning still differs across them.

## The table

| Limit | claude-code | codex | antigravity | opencode | pi | grok-build | delegate |
|---|---|---|---|---|---|---|---|
| `run_limits.max_turns` (main-thread model API calls on every harness, see below) | native CLI cap, plus a harness backstop when call N+1 begins | a call runs from its first item to its `thread/tokenUsage/updated`, and one that ran tools opens the next call there | a call runs from its first new MODEL step to the step carrying its usage | one `step_start` step | one `turn_start` turn | native `--max-turns N` only (main-agent model rounds; sub-agent calls do not count) | a call opens on its first streamed text, or on its `usage` frame when it streams none; a tool-only call N+1's first tool can start before the kill |
| `run_limits.turn_timeout` | watchdog, SIGKILL on the CLI subprocess | watchdog + cooperative interrupt | watchdog, plus an earlier internal poll deadline at 80% of it (see below) | deadline enforced in-loop and on the final reap; SIGTERM→SIGKILL on the CLI's whole process group | deadline enforced in-loop and on the final reap; SIGTERM→SIGKILL on the CLI's whole process group | deadline enforced in-loop and on the final reap; SIGTERM→SIGKILL on the CLI's whole process group; the CLI's own 300 s response deadline fires first and is recorded as `agent_timeout` — raise it with `agent.response_timeout` | deadline checked both between reads and while blocked inside one (`asyncio.wait_for`); force-kills the host subprocess and drops the handle so the next turn respawns |
| `run_limits.task_timeout` | orchestrator-level, agent-agnostic | orchestrator-level, agent-agnostic | orchestrator-level, agent-agnostic | orchestrator-level, agent-agnostic | orchestrator-level, agent-agnostic | orchestrator-level, agent-agnostic | orchestrator-level, agent-agnostic |
| `run_limits.max_turn_retries` | orchestrator-level cap on whole-turn retries | orchestrator-level cap on whole-turn retries | orchestrator-level cap on whole-turn retries | orchestrator-level cap on whole-turn retries | orchestrator-level cap on whole-turn retries | orchestrator-level cap on whole-turn retries | orchestrator-level cap on whole-turn retries |
| `run_limits.stop_early` | cooperative `should_stop` | cooperative `should_stop` | cooperative `should_stop` | cooperative `should_stop` (event granularity) | cooperative `should_stop` (event granularity — Pi streams incrementally) | cooperative `should_stop` (event granularity) | cooperative `should_stop`, polled per forwarded SDK event; the host is abandoned (no interrupt command exists) and a fresh one spawns for the next turn |

## Timing capture

What each harness records about *when* things happened, and how much of a task's
wall clock its numbers account for.

| Field | claude-code | codex | antigravity | opencode | pi | grok-build | delegate |
|---|---|---|---|---|---|---|---|
| `generation_duration_ms` RAW window (the reducer's part) | harness clock: previous SDK event → this message | SDK item stamps | harness clock: previous flush → this flush | harness clock: previous `step_finish` → this one | harness clock: previous `turn_end` → this one | harness clock: previous main `usage` → this one | harness clock: turn start → the turn's single flush (see below) |
| tool time subtracted from it | centrally | centrally | centrally | centrally | centrally | centrally | centrally |
| what the **first** window covers | the first `message_start`, so CLI boot + TTFT are OUTSIDE it | the first SDK item's own start, so CLI boot + TTFT are OUTSIDE it | the first MODEL-source `Step`, so dispatch + TTFT are OUTSIDE it | the first `step_start`, so CLI boot + TTFT are OUTSIDE it | the first `turn_start`, so CLI boot + TTFT are OUTSIDE it | the first `text`/`thought` (or `usage`) after spawn, so CLI boot + TTFT are OUTSIDE it | the WHOLE turn — there is only one window per turn (see below) |
| `harness_startup_ms` (turn head) | ~3.6 s — CLI boot fused with TTFT | ~3.1 s — CLI boot fused with TTFT | ~4.7 s — dispatch fused with TTFT (its harness process is spawned once at startup, not per turn) | ~2.5 s — CLI boot fused with TTFT | ~0.23 s — CLI boot fused with TTFT | not yet measured | ~0 — the single window's mark IS the turn start, so there is no head left to measure |
| `harness_teardown_ms` (turn tail) | ~1.3 s | ~13 ms | ~7 ms | ~26 ms | ~19 ms | not yet measured | ~0 — the window closes at the same flush the turn ends on |
| tool `duration_ms` source | measured around the tool result | SDK `completed_at_ms − started_at_ms`; the item's own `duration_ms` only as a fallback | measured ACTIVE → DONE | measured around the tool event | measured around the tool event | measured around the tool event | measured around the `tool_result` event |
| `execution_started_at` / `execution_completed_at` | derived from the measured duration | SDK stamps (both, or neither) | measured at ACTIVE / DONE | measured | measured | measured | measured |
| `generation_completed_at` | set | `None` — see below | `None` | `None` | `None` | `None` | set |
| `message_id` source | SDK `message_id`; `None` when the stream carries none; `subagent-<tool_use_id>` for a synthesized sub-agent terminal | synthetic `turn_id-msg-N`, shared across the sub-messages of one generation; `turn_id-subagent-N` for recovered sub-agent generations | synthetic `turn_id-msg-N`, one per generation | CLI `messageID`; `None` when absent | CLI `responseId`; `None` when absent | synthetic `turn_id-msg-N` (the stream has no response id) | synthetic `<turn_id>-msg-0` (exactly one per turn) |
| `Σ generation + ∪ tool + head + tail ≈ turn duration` | yes [^identity] | yes [^identity] | yes [^identity] | yes [^identity] | yes [^identity] | yes [^identity] | yes, trivially — one window IS the turn |
| clock basis for recorded stamps | one `TurnClock` per turn | SDK epoch ms (`_ms_to_dt`) — the subprocess's own clock, unreachable from the host, for BOTH window bounds and tool spans | one `TurnClock` per turn | **MIXED**: window bounds on the host `datetime.now()` (`:362`, `:696`); tool spans on CLI epoch ms (`_epoch_ms_to_dt`, `:406`/`:462`) | one `TurnClock` per turn | one `TurnClock` per turn | one `TurnClock` per turn (its raw `datetime.now()` bounds drifted from the monotonic `duration_seconds` on Windows and put the tail past the whole turn) |
| turn bracket (`AgentStartEvent` / `AgentEndEvent`) stamp | the same `TurnClock` (**CE064**) | raw `datetime.now()` — consistent with its epoch-ms bounds | the same `TurnClock` (**CE064**) | raw `datetime.now()` — consistent with its epoch-ms tool spans | the same `TurnClock` (**CE064**) | the same `TurnClock` (**CE064**) | the same `TurnClock` (**CE064**) |
| window built by `timing.py::close_window` | yes | yes | yes | yes | yes | yes | yes |

[^identity]: "yes" is load-bearing, and THREE sensors check it, each seeing
something the others cannot.

`tests/test_timing_identity_contract.py` is the committed two-sided one: it
drives every built-in reducer off a scripted clock, through a real
`EventCollector`, and asserts the four buckets tile the turn to the
MILLISECOND. Magnitudes are only real where a scripted clock makes them real,
which is why it is not in the golden corpus.

`tests/_fixtures/golden_streams/_scrub.py` replays recorded streams but asserts
only `overshoot <= …` — it catches a bucket claiming MORE time than the turn
contains and says nothing about one claiming less. It cannot be made two-sided
either: those replays run in ~0.3 ms of synthetic wall clock, where a relative
bound is vacuous. Nor can it see magnitudes at all — `SCRUB_KEYS` masks
`generation_duration_ms` and both bounds to a placeholder, so a snapshot records
that a window was measured, never what it measured. That is not a gap to close;
it is why the contract test exists.

`scripts/timing/decompose_run.py --max-residual-pct N` is the two-sided check on
LIVE runs, gating each turn's `|residual|` as a share of its own wall clock.
`.github/workflows/pr-checks.yml` runs it over the `smoke-pass` bucket's real
`task.json` files, which covers claude-code only (`experiments/default.yaml`
sets that type); run it by hand for the others.

**`generation_duration_ms` is model-generation time, not `completed_at − started_at`.**
Every harness can have tool execution inside a generation window, and it is
subtracted out of every one of them — **once, centrally**, by
`timing.py::subtract_tool_time`. No reducer does it itself; each
publishes the raw window (see the two sections below). Every harness has the
problem: Antigravity reports a `Step` for the tool and only a later rise in
the conversation's billed usage cuts the message; Codex's message window is seeded from
the first item's start and extended to the last item's completion; OpenCode, Pi
and claude-code tile, each window opening where the previous one closed and
running to the next, with every tool call in between running inside. In each the
span between the recorded bounds legitimately CONTAINS tool time that the model
did not spend generating. What comes out is the **union** of the resolved
main-thread tool intervals clipped to the window
(`coder_eval/timing.py::busy_ms`), never the sum, because tool calls overlap:
Antigravity resolves several from one `Step` and backgrounds anything over ten
seconds, and Codex spawns collab agents concurrently. Summing them
over-subtracts by exactly the overlap and, with enough concurrency, drives the
result to a clamped zero.

The consequence worth knowing: on an emission that carries *only* a tool call,
the whole measured window was that tool running, so the recorded generation
time is legitimately `0.0`. That is a measurement, not a placeholder — `None`
is what "never measured" looks like.

**One helper opens all five windows, and the subtraction is not in it.** Every
reducer calls `coder_eval/timing.py::close_window`, which is now only the
window's own geometry: tile from the mark, keep a stamp that went backwards
from inverting the span, clamp at zero. It had been copy-pasted four times, and
Pi shipped a variant that measured from its own turn start — so every
inter-turn gap fell into no bucket, and nothing failed, because the identity
above is asserted on one side only. **CE061** requires any module in `agents/`
publishing a measured `generation_duration_ms` to import the helper, and is now
**exemption-free**: claude-code was its one permanent `# noqa` and no longer
needs it.

**Tool execution comes out of the windows ONCE, at the collector.**
`timing.py::subtract_tool_time` takes the union of the main-thread
tool intervals, clipped to each window, out of the raw spans the reducers
publish. Before, that happened five times in five places — four inside
`close_window` as the reducer flushed, claude-code once at finalization — while
the head and the tail were already computed centrally at the same seam. That
asymmetry was the complexity, and every timing defect on this branch lived in
the per-reducer bookkeeping around the subtraction rather than in the
subtraction: when to reset a span list (clearing it at `step_start` wiped a span
before the flush could subtract it — a 100% overstatement of that window), when
to clear a spent start stamp (a second flush with no intervening start
republished the previous span — 3000 ms of generation for a 2000 ms turn), when
to advance the mark. Those three lists, their reset rules, and the bounding of
still-open calls are all deleted. **CE063** stops a sixth harness rebuilding
them: no module in `agents/` may import `busy_ms`.

Two consequences worth stating, because both are behaviour changes:

- **A call still open when a window closes is no longer subtracted at that
  boundary.** The reducer used to bound it at the window's end and take that
  slice. The collector sees every span at once, so the call is subtracted from
  the windows its REAL interval overlaps, once it resolves — no approximation.
  A call that never resolves has no `execution_completed_at`, contributes
  nothing, and says so.
- **Codex's two sub-messages are one group.** They share a pair of bounds and
  divide the window by output-token share; the collector groups on the bounds
  (not on `message_id`, which OpenCode and Pi can legitimately leave `None`),
  subtracts the overlap once, and re-apportions so the parts still sum.

**Two clock bases remain, and the row above says which.** Antigravity, Pi,
claude-code and Delegate derive every recorded wall stamp from one `TurnClock` per turn, so
a turn's bounds and the tool spans subtracted from them cannot disagree, and
neither can be moved by a DST transition or an NTP step inside the turn.
Antigravity needed it first: its span was monotonic while its tool intervals
were wall, which is the only reason its window could go negative, and the clamp
that caught it was indistinguishable from a real instant generation. Pi and
claude-code needed it for the other reason — their stamps were naive-local, and
nightly runs start at 04:18 and last hours, so an hour-long jump landing in a
millisecond field is reachable rather than theoretical.

**The turn BRACKET is on that clock too, and was the last seam that was not.**
`timing.decompose_turn` produces `harness_startup_ms` / `harness_teardown_ms` by
subtracting a generation-window bound from an `AgentStartEvent` /
`AgentEndEvent` timestamp, so those two stamps have to share a basis. All three
clocked harnesses derived their window bounds from the `TurnClock` and let the
bracket fall back to `StreamEvent.timestamp`'s `default_factory=datetime.now` —
a monotonic-derived stamp and a raw wall stamp meeting inside one subtraction.
Measured on a live antigravity turn:

```
PROBE tail: elapsed=-0.017000ms busy=0.000000ms raw=-0.017000ms
            last_completed = 09:05:22.033099
            agent_end      = 09:05:22.033082
```

an `AgentEndEvent` stamped 17 us BEFORE its own last message finished, which
cannot happen — the event is constructed strictly after the final flush.
`decompose_turn` clamped the negative and published `0.0`, "measured, and
instant", for a harness whose real tail is ~0.1 ms; the same task now records
0.035 ms. It surfaced only here because the drift between the two clocks is
tens of microseconds and antigravity holds its process across turns, so nothing
happens between its last flush and its end event; every other harness books a
tail of 7-543 ms, where the drift is invisible rather than absent. **CE064**
keeps a sixth harness from reintroducing it: a module under `agents/` that
imports `TurnClock` must pass an explicit `timestamp=` on both brackets. Codex
and OpenCode have no `TurnClock`, so the rule does not see them and their raw
`datetime.now()` bracket stays — which is *consistent* with their own CLI-epoch
bounds rather than a gap.

claude-code has exactly one raw `datetime.now()` left, on the synthesized
sub-agent terminal message. Those bounds are an admitted placeholder for a
generation that arrives as a tool result and is never streamed
(`generation_duration_ms is None`, `parent_tool_use_id` set), which is what
excludes the message from `subtract_tool_time` and from the head/tail bracket.
A stamp no bucket reads has no basis to share.

Codex and OpenCode are **not** converted, and their reasons are DIFFERENT — they
were stated as one, and that reading described a state OpenCode is already in.

**Codex** is genuinely single-basis: both its window bounds and its tool spans
come from `_ms_to_dt` over the CLI's own epoch milliseconds, which cannot be
re-derived host-side. Converting only the window bounds would put two bases
inside one `busy_ms` subtraction — relocating the defect instead of removing it —
so it stays whole, and keeps the naive-local exposure.

**OpenCode is already mixed, today.** Its window bounds are host
`datetime.now()` (`opencode_agent.py:362` at `step_start`, `:696` at
`step_finish`) while its tool spans are CLI epoch ms (`:406`, assigned to
`execution_started_at` at `:420`, and `:462`), so the two bases already meet
inside one subtraction. The argument for leaving it is therefore not the Codex
one: it is that a monotonic-derived anchor would trade a narrow NTP exposure on
the window bounds for intra-turn drift against the CLI's own tool stamps, which
is the larger of the two. The mixed basis is recorded here rather than defended
as uniform.

Deadlines on every harness stay on raw `time.monotonic()` and must — a deadline
may not move when the wall clock steps.

**HISTORY — why claude-code needed a special case at all.** It was once exempt
from subtracting entirely, on the premise that because it marks the end of the
previous SDK event and reads again when the next message arrives, a tool's
execution falls *between* two windows rather than inside one. Measured, that
premise does not hold: a tool's timer starts at the **emission** carrying its
`tool_use` block, and one assistant turn spans several emissions, so a later
emission's window runs concurrently with a tool already timing. On a task
issuing five parallel writes, five reads and two concurrent `Bash` calls the
overlap was 482 ms and 340 ms on two ~18-25 s turns, and the four-bucket
residual came out at exactly `-481 ms` and `-339 ms`. (That run is pinned at
`scripts/timing/corpus/claude-code.json`, which still reconciles at
-481 ms — it is a RECORD of the defect, not of current behaviour; see the README
there.)

It could not subtract while flushing, because a tool issued by an earlier
emission is still running when the next window closes and its interval does not
exist yet — so it subtracted once at finalization instead, in a method of its
own. Central subtraction dissolves the special case: the collector is *already*
the place where every span is known, so claude-code needs no separate pass and
no exemption.

Its window is also now measured on ONE clock, and that clock is a `TurnClock`.
The duration used to be a monotonic delta while the bounds were wall stamps,
which is exactly the split `TurnClock` exists to eliminate — and it became
load-bearing with central subtraction, which clips WALL tool spans against
those WALL bounds. A monotonic-measured duration would have had the two
disagreeing inside one subtraction, which is the defect that let Antigravity's
window go negative. Sharing raw `datetime.now()` fixed the disagreement and
left both sides naive-local; deriving both from the turn's monotonic anchor
removes that too. The clock is INJECTED into `_ClaudeTurnState` rather than
read from a module global, because a derived stamp escapes a monkeypatched
`datetime` — a test that patched one would quietly measure the real clock and
pass. `_resolve_pending_command` takes the reading as an argument for the same
reason: it stamps the tool span that is clipped against those bounds, so a
second basis at that one call site would put two clocks inside one subtraction.
`turn_start_time` stays raw monotonic and is untouched: `duration_seconds` and
the turn deadline read it, and a deadline must not move when the wall clock
steps.

**The head and tail are measured, not normalized.** Generation and tool are
only two of the four buckets. The turn's **head** (turn start → first
generation window) and **tail** (last window → turn end) are booked as
`TurnRecord.harness_startup_ms` / `harness_teardown_ms`, computed once at the
`EventCollector` seam by `coder_eval/timing.py::decompose_turn`. The tool term
is the **union** of the command intervals, for the same reason the subtraction
above is — Pi resolved a `Write` and a `Bash` overlapping by 18.4 ms in one
measured turn, and summing their durations books that overlap twice — and it is
the THIRD stored bucket, `TurnRecord.tool_union_ms`, written at the same seam
from the same span set the head and the tail are measured against. Generation is
deliberately not stored: it is a one-line sum over the message stream, and the
reconciliation entry exists so a consumer sums that stream rather than reading a
separate aggregate. The tool union is the opposite case — union arithmetic plus
a sub-agent filter — which is what a dict consumer cannot cheaply reproduce. The head
and tail exclude tool execution by that same rule and that same helper, which
is what keeps the four buckets disjoint: a tool is not confined to a
generation window (Antigravity force-closes an orphan at finalization, inside
the tail, and backgrounds anything over ten seconds), so a span that escapes
one would otherwise be counted both as tool and as head or tail. With all
four buckets and the union, six live turns per harness reconcile to within
1.7 ms of `duration_seconds` (worst case 0.014% of wall clock; the residual is
clock skew, since head and tail are measured between wall-clock event stamps
while `duration_seconds` is the agent's own monotonic span, and its sign flips
between harnesses). `scripts/timing/decompose_run.py` reproduces the table. The head and tail
figures in the table above are means of six live `tasks/hello_date` turns per
harness and move with CLI cache warmth, so read their ORDER OF MAGNITUDE, not
the digits.

**Windows tile ACROSS a tool result, on every harness.** claude-code used to
reset its generation mark when the tool-result `UserMessage` arrived, so the
next window opened at the result rather than tiling from the previous
emission. Everything in between — SDK transport, CLI processing, next-request
dispatch — fell into no bucket. The live stream delivers TWO user messages per
tool call, ~2 s apart, and the mark was reset on each, so the window opened at
the LAST one: measured on `tasks/dataset_example.yaml` at 1.94 s lost from an
11.7 s turn, 16-28% of wall clock, and it is what failed CI's residual gate.
The mark is now left where `on_assistant_message` put it and the tool's own
interval is removed centrally by `subtract_tool_time`, exactly as pi does with
`gen_mark`. Same task after the fix: 0.02%.

Why it survived so long is the more useful half. A tool-heavy shape cannot see
it — three concurrent `sleep 3` calls make the tool union absorb the interval
and the residual reads 0.05%. Neither can a single-tool-result fixture:
claude-code reconstructs `execution_started_at` by subtracting the measured
duration from the resolve instant, so with one message the discarded interval
and the tool's own span are the SAME milliseconds and the identity closes
either way. It takes a FAST tool plus a SECOND user message carrying no tool
result to separate them, which is what
`test_a_slow_tool_result_round_trip_is_not_lost` scripts. Two earlier drafts of
that test could not fail.

**Four turn buckets, two task buckets — and they are different scopes.** The
four above tile ONE TURN and their identity (`head + Σgeneration + UNION(tool)
+ tail == the turn's span`) is asserted to the millisecond by
`tests/test_timing_identity_contract.py`. A task's wall clock is longer than
its turns, and the difference is the orchestrator's own work: criterion
discovery, sandbox provisioning, `agent.start()` and `pre_run` before the first
turn; criteria checking, `post_run` and cleanup after the last. Those are
booked as `EvaluationResult.setup_ms` and `EvaluationResult.grading_ms` —
TASK-scoped, deliberately NOT a fifth and sixth member of the turn's four.

Folding setup into the first turn's `harness_startup_ms` was considered and is
wrong three times over: it would break the turn identity by construction; a
dialog-mode task runs N turns against ONE setup, so turn 1 would stop being
comparable with turns 2..N; and it is not harness time at all — measured at
~1.86 s for claude-code and pi alike on the same machine, which is the tell.

Naming them is what makes the evalboard's **Unaccounted** cell a residual
rather than a label. It used to hold a ~1.9 s constant on every row, which
reads as 10% of a 19 s task and would read 60% of a 3 s one.

`setup_ms` is marked from the top of `run()` and not from `_setup()`, which
matters more than it sounds: instrumenting the seams showed **733 of the
remaining 758 ms was one call**, `utils.get_version_info()`, which shells out
for the git commit and every CLI's `--version` while `EvaluationResult` is
being constructed — before `_setup()` is reached. Marking from `_setup()` left
it outside every named bucket. The rest of that 758 ms was `post_run` (32 ms),
`_cleanup()` (1.4 ms), `task.json` persistence (1.9 ms) and ~5 ms of loop
preamble.

Measured after the move: **42 ms, 0.26%** of task wall clock on a 16 s
claude-code task. What remains is that tail — `post_run`, sandbox preservation,
persistence and post-`AgentEnd` reaping — with no single nameable phase left in
it, which is what "unaccounted" should mean.

NOTE `setup_ms` therefore carries a ~733 ms constant that is instrumentation
overhead rather than work the task needed. Naming it is not the same as making
it cheap; caching `get_version_info()` across a batch run is the obvious
follow-up and would take ~0.7 s off every task in a suite.

**The head means one thing on all five.** It is the wall clock from the turn
starting until the harness first observed **model output**, and that instant is
also where the harness opens its first generation window — which is what keeps
the head and the generation disjoint so the four-bucket identity still closes.
The per-harness first-output signal:

| harness | first observed model output |
|---|---|
| claude-code | the first `message_start` stream event |
| codex | the first SDK item's own start |
| antigravity | the first MODEL-source `Step` (a SYSTEM/USER Step does not seed) |
| opencode | the first `step_start` |
| pi | the first `turn_start` |
| grok-build | the first `text` / `thought` line (or a `usage` line with nothing before it) |

What the head CONTAINS still differs, and that part is deliberately **not**
decomposed. **Every harness spawns a process** — the distinction is WHEN. claude-code,
codex, opencode, pi and grok-build spawn theirs per turn, so their head fuses that boot with
provider resolution, dispatch and TTFT, and the stream carries no marker between
them (measured on OpenCode: the process spawns in ~3 ms and its first
`step_start` lands at ~3.9 s). Antigravity spawns its bundled `localharness`
binary ONCE, in `start()`, and holds it across every `communicate()` — so there
is no boot inside the turn for its head to contain, and its head is dispatch plus
TTFT. That is a real property of the harness rather than a measurement artifact,
which is as far as unification can honestly go.

So the fields are named for the **interval they measure**, never for what they
contain. Do not rename them `cli_boot_ms` or `ttft_ms` — that would claim a
split nobody performed. A measured `0.0` head is an answer; `None` is what
"never measured" looks like (a turn that produced no assistant message).

**The table's head figures are SINGLE-TURN.** They are means of six live
`tasks/hello_date` turns. A simulation (dialog) task runs each turn as its own
`communicate()`, so on the per-turn-spawn harnesses turns 2..N book a full
process boot *plus* session-transcript replay into `harness_startup_ms`, and
will read well above these numbers. That is correct under the definition and is
an improvement — the same time was previously hidden inside the first
generation — but do not read a dialog run's larger head as a regression against
this table.

**HISTORY — why claude-code and antigravity used to report `0.0`.** Both
stamped their first window's mark when the turn state was built, *before*
`AgentStartEvent` was emitted, so the head was a small negative that
`decompose_turn` clamped. The `0.0` was therefore a clamped inversion published
as "measured, and instant" — the exact confusion CE058 exists to prevent
everywhere else — and everything those harnesses spent before their first model
output was booked as the first generation instead: **~3.6 s per turn on
claude-code and ~4.7 s on antigravity**, inflating every generation figure, the
Generation split percentages and the 10 s slow-generation bar on the two
most-used harnesses.

The re-seed was rejected once, on the premise that claude-code runs the model
in-process so "the interval from turn entry to the first message is msg0's
generation". That premise was simply wrong: `claude-agent-sdk` spawns the
`claude` CLI as a subprocess (`anyio.open_process`) and `_pump_messages` calls
`query()` once per `communicate()` — a fresh CLI per turn, the same shape as
codex, opencode and pi. Nor was antigravity ever the in-process counterexample
it was described as: it spawns `localharness` too, just once at `start()`
rather than per turn.

Both re-seeds are **once per turn**. `message_start` and `Step` each arrive
many times; re-seeding on every one would stop the windows tiling and drop the
gap before the next emission — a tool result landing, then the next request
going out — into no bucket at all, which is the defect Pi shipped with. Neither
flag needs a reset: both harnesses build a fresh turn state per
`communicate()`, so it is per-attempt by construction. A turn that streams no
`message_start` / no `Step` never re-seeds, keeps the turn-entry mark and
clamps to `0.0` exactly as before.

**Why Codex leaves `generation_completed_at` as `None`.** It means "when the
model finished emitting the `tool_use` block". Codex's stream does not carry
that per tool; deriving it from the flush time would be a guess. Note also that
`CommandTelemetry.timestamp` is the tool's own start on codex, antigravity,
opencode, pi and grok-build, and the generation-completed moment on claude-code. Nothing
orders on it — `TurnRecord.commands` is sorted by `sequence_number` — but the
field's own docstring still describes only the claude-code reading.

**Codex `duration_ms` covers more than the command run.** Derived from the item
stamps, it is the item's lifecycle (queueing and approval included) rather than
the SDK's own narrower command-execution figure, which it deliberately overrides
— the SDK reported `0` for 70 of 211 commands in one nightly. `fileChange` and
generic tool items now carry a duration where they previously carried none, so
`avg_command_time_ms` and `total_command_time_ms` for a Codex run describe every
tool call rather than shell commands alone.

**`message_id` is what splits the timeline.** The evalboard joins assistant
emissions into one row only when they share a `message_id`
(`evalboard/lib/runs.ts`); an emission without one is never joined, so each of
its content blocks renders as its own row. Antigravity's `Step` stream carries
no message id, so the harness synthesizes one. CE060 makes the kwarg mandatory
in `src/coder_eval/agents/` for that reason.

A missing `message_id` is a *display* defect, not an accounting one — the
consumer SUMS a group's token buckets and durations, so every total, percentage
and cost is identical however the blocks are grouped, as is the reconciliation
residual. But it is not cosmetic: each split block counts as its own emission,
which skews three displayed figures — the thinking-cost simulator's per-call
cache cascade (`calls` in `evalboard/lib/thinkingSim.ts` is the number of
grouped emissions, and the cascade is quadratic in it), the `Messages` count
and timeline heading, and the "slow generation" count, whose 10 s bar applies
per emission.

The two synthetic schemes read differently on purpose: Codex deliberately REPEATS one
id across the sub-messages of a single generation — that is exactly the "the
CLI split one API response" signal the field exists to carry — while
Antigravity's are all distinct, because it emits one message per generation
with every block inside it. Runs recorded before a harness captured the field
still carry `null` and still depend on the gap fallback, which is why it stays
— and so does a current OpenCode or Pi message whose payload omitted the id,
which is the case CE060 cannot see (it requires the kwarg to be present, not
non-`None` at runtime). OpenCode tiles its windows contiguously too, so it is
the other harness where a missing id can still collapse a turn.

### Time to first token is not measured

Nothing records it **as its own field** today — there is no `ttft` or
`first_token` symbol anywhere in `src/`, `evalboard/`, `docs/` or `tests/`.

But most of its value for the TURN is already delivered: `harness_startup_ms`
now measures the wall clock up to the harness's first observed model output on
every harness, which is a time-to-first-output latency for the first generation.
Two things a separate `first_delta_latency_ms` would still add — and the design
below is about both, so do not read this paragraph as retiring it:

1. **Per-generation latency**, not just the first. The design measures from
   EVERY window's mark, so it reports a first-delta latency for each emission;
   the head covers only the interval before the first one.
2. **The boot/prefill split** inside the head on the per-turn-spawn harnesses —
   which is the part that genuinely cannot be derived, because no stream carries
   a marker between them.

This section is the design, so the next person to want it does not re-derive it.
Nothing below is implemented.

**The mark is the measure-from point, and every reducer already keeps one.**
Each one records the moment its current generation window opened — which is
exactly what a latency is measured from. Read the current attribute off `src/`
rather than trusting a table here; the last note that transcribed those names
went stale in precisely that way.

**The first-delta signal already exists in every reducer.** claude-code has raw
`content_block_delta` (already delivered — `include_partial_messages=True`),
codex `item/agentMessage/delta`, antigravity `step.content_delta`, OpenCode the
text part event, Pi `text_delta`.

Four rules, each of which changes what gets built:

- **Name it `first_delta_latency_ms`, never `ttft_ms`.** Four harnesses' windows
  tile, so the mark is the *previous step's close* and the interval fuses
  queueing and tool time. That is queue latency, not prefill latency. Only
  claude-code's `message_start` sits near "the request went out". This is the
  same rule the head and tail already follow: a field is named for the interval
  it MEASURES, never for what it contains.
- **It is never a fifth bucket.** It is a sub-interval of head + first window.
  Adding it to the four-bucket identity breaks the disjointness the whole
  design rests on. Report it beside the identity, never inside it.
- **Take the first delta of ANY kind**, not the first visible-text delta. The
  codex, OpenCode and Pi handlers ignore thinking deltas, so a reasoning-heavy
  turn would report its first token late by the entire thinking phase.
- **Never write `0.0` for "not measured"** (CE058). Use `None` when no delta
  arrived.

The verification hook is `tests/_fixtures/golden_streams/_scrub.py`'s
`assert_timing_captured`, where a floor belongs; the five
`tests/_fixtures/golden_streams/*_fixtures.py` modules already carry the deltas
needed to drive it.

### Known divergences

- **Antigravity books orphan-poll waiting as agent duration.** A task can spend
  `0.8 × turn_timeout` waiting on a tool call that never reaches DONE — 14 tasks
  and 9.6h of one 83h run. Only CLOSED tool intervals are subtracted, so that
  wait stays inside whichever generation window contains it, and the force-close
  records `execution_completed_at` while leaving `duration_ms` as `None`
  (audit P2-1).

- **`TurnStartEvent` is emitted at inconsistent points.** Antigravity and Codex
  fire it at turn entry, before the pump; claude-code, OpenCode and Pi fire it
  when a generation begins. Nothing in the timing accounting reads it — the
  head and tail are measured from the first and last `AssistantMessage`
  instead, which is uniform across all five — so this is recorded rather than
  fixed. It is NOT a `max_turns` hazard: no cap reads it, and `_turn_starts` feeds
  only `assistant_turn_count` on the no-`AgentEndEvent` fallback path. The real
  cost of normalizing it is that the event drives the live renderers, so moving
  it changes the turn boundaries users watch during a run.

Both are deliberately deferred; see `c/time-bugs-audit.md` for the
measurements.

**Older records can have a tool `duration_ms` with no execution bounds.** Codex
records from before `_item_timing` landed on 2026-09-10 have this shape, and so do
records from `delegate-sdk`, the out-of-tree agent in `coder_eval_uipath` that the
built-in `delegate` replaced. Such a tool call cannot be placed on a timeline, so it
contributes to NO bucket on either surface. Python drops it
(`timing.main_thread_tool_spans` filters on `is not None`), and
`evalboard/lib/timing.ts::toolExecutionMs` does not fold the bare duration into its
union: a duration with no bounds would double-book whatever it overlapped and could
make the four-bucket residual negative. Its time reads as **Unaccounted**, which is
what that cell means: measured, but not placeable. On historical codex runs, this
moves ~8 h in aggregate out of Tool exec and into Unaccounted. No built-in agent
writes this shape now.

## Sub-agent tool calls

Only claude-code and codex nest a sub-agent's work under its spawn row
(`parent_tool_use_id`); the other harnesses record no sub-agent path.

| | claude-code | codex |
|---|---|---|
| spawn row | `Agent`, with the brief in `description` / `prompt` | `Agent` (`operation: spawnagent`), from a v1 `collabAgentToolCall` or a v2 `subAgentActivity` `started` item; on v2, no prompt (the spawn message is encrypted) and no model |
| the child's generations | nested live, with the child's real model | nested after the turn, rebuilt from the child's rollout under `$CODEX_HOME/sessions`, priced at the parent's model on v2 |
| the child's shell commands | one `Bash` row per call, status and `duration_ms` measured live | one `Bash` row per command, with its exit code, rebuilt from the child's rollout (CLI 0.156.1 and later); no `duration_ms`. See [Codex § Sub-agents](CODEX.md#sub-agents) |
| when the rows exist | during the turn, so live criteria see them | after the turn, so live criteria and `stop_early` do not see them |

## `max_turns` counts model API calls on every harness

One turn is one main-thread model API call, the unit Claude Code's `--max-turns`
counts. `max_turns: N` lets the agent make N calls and still runs the tools the Nth
call asked for. The turn ends when call N+1 begins, so a reply that finishes within
N calls completes normally. Sub-agent calls do not count. `TurnRecord.num_turns`
reports the same count, and a turn the cap ended reads N+1, as the Claude Code CLI
reports it.

Each harness finds the call boundary in its own stream (the table above):

- **claude-code** applies the cap in the CLI, and the harness reads the CLI's
  `error_max_turns` stop. The CLI does not apply it on every route, so the harness
  also counts distinct main-thread `message_id`s and ends the turn itself when call
  N+1 begins.
- **Codex** sends `thread/tokenUsage/updated` after a call's tools finish. Context
  compaction also sends a zero-delta context-size estimate; that bookkeeping
  update does not count as another call. The compaction model call itself counts,
  unlike Claude Code's compaction, which emits no main-thread assistant message.
  An item starts as its tool runs, so waiting for the next call's
  first item would let one tool of call N+1 act. A call that ran tools therefore
  opens the next call at its `tokenUsage`, since the results always go back to the
  model, and the cap fires before call N+1 can run anything.
- **Antigravity** bills each call on the conversation's cumulative usage, not on a
  step, so a rise in that total closes the call, and the next call opens with a MODEL
  step at a new `step_index`.
- **OpenCode** and **Pi** stream one `step_start` or `turn_start` per call.
- **Grok Build** applies the cap in the CLI only (`--max-turns N`), which counts
  main-agent model rounds and not sub-agent calls. The CLI runs the tools of call N,
  then ends with `max_turns_reached` and exit code 1, which the harness reads as
  `max_turns_exhausted`, not as a crash. The CLI makes no call N+1, so
  `TurnRecord.num_turns` reads N, not N+1. There is no harness backstop: it would
  be a second path to the same flag, with a different count.
- **Delegate** streams a call's text, then writes the call's `usage` frame, then
  runs the call's tools. It runs a batched reply's tools one at a time, so one call
  streams `tool_call`, `tool_result`, `tool_call`, `tool_result`, and a tool event
  cannot mark a call boundary. A call therefore opens on its first `thinking` or
  `message` event. A tool-only reply streams no text, so it opens on its `usage`
  frame. A call N+1 that streams text is cut at that text, before any of its tools.
  A tool-only call N+1 is cut at its `usage` frame, and its first tool can start
  before the kill: the host starts a call's tools right after the frame, and the
  stream gives no earlier boundary. The host's own `maxSteps` option does not stop
  the turn, so the adapter does not send it and enforces the cap itself. A host that
  sends no `usage` frames counts only the calls that stream text. The calls under
  the cap keep their tokens and cost.

Every harness enforces the cap on the same loop boundary as the
cooperative early stop, then kills or cancels the in-flight turn so the cap stops
spend. A run cut this way finalizes cleanly as `max_turns_exhausted`. It is not a
crash, and it is not retried.

One call can carry several parallel tool calls, so `max_turns` bounds model calls,
not tool calls. A model that batches does more work per turn, on every harness
alike.

The count is per iteration: each retry and each dialog exchange starts at zero. A
dialog whose agent hits the cap inside an exchange ends with `stop_reason:
agent_max_turns`. That is distinct from `max_turns`, the simulator's cap on
exchanges.

### What a capped run looks like

The signals a capped run leaves behind, on every backend:

- Criteria are still checked against whatever the agent produced, because the cap is
  an ordinary end-of-run rather than an error. So a capped run that nonetheless
  satisfies its criteria finishes as `SUCCESS`; one that does not finishes as
  `MAX_TURNS_EXHAUSTED` (reporting category `failed`, icon `M`). Never `ERROR`,
  and never retried.
- `max_turns_exhausted: true` on the task record.
- `num_turns` is the cap plus one.
- The calls under the cap are recorded whole. Two things can add a further
  *recorded* command, and neither means the cap leaked:
    - A tool call from call N+1 that the harness saw before it stopped is
      force-closed and recorded with `result_status: unknown` rather than dropped,
      so the trajectory shows what was interrupted.
    - On Codex, a sub-agent's inner tool calls are recovered from its rollout after
      the pump stops, so the child's work and its tokens still reach the record. The
      cap bounds what the model was allowed to do, not what the record may explain.

## What a timeout looks like

On Claude Code and Codex a `turn_timeout` breach is a *failure*: the watchdog fires
at the deadline, the partial turn is preserved on `pending_turn`, and the turn is
marked `crashed`.

Antigravity stops earlier and more gently, for the reason in the next section.

## Antigravity backgrounds anything over 10 seconds

The Antigravity localharness has a **10-second maximum synchronous wait** for shell
commands. Past it, the harness moves the command to a background task and hands the
model a task id instead of a result. That is harness behavior, not something
coder_eval configures.

What coder_eval does about it: the turn polls for the backgrounded result rather
than finalizing the moment the step stream goes idle, so slow work does finish and
its real exit code reaches the model. Without that poll, a command over the 10s
boundary left the tool call unresolved and the turn was graded on work that had not
happened yet.

The wait is bounded by **80% of `turn_timeout`** (or 120 five-second cycles when the
task sets no timeout), not by `turn_timeout` itself. A job that outlives that bound
is force-closed as unresolved and the turn is graded on everything else, where
Claude Code and Codex instead raise a turn timeout and mark the turn crashed.

So the residual divergence is the terminal signal, not whether slow work completes:
a long `npm install` or build runs to completion here the way it does on the other
two, but a command that never finishes reads as an ordinary low score rather than a
timeout.

## Timeouts are not turn caps

A timeout is a *failure* (partial turn captured, error status); the turn cap is a
*clean stop*. Conflating them is the mistake this page exists to prevent: a task
whose cap fires should not look like a task whose harness hung.

## The context window cap per harness

`agent.context_window` is not a run limit, but the same promise applies: one value
must mean the same cap on every harness that accepts it. It is the context window, in
tokens, that the harness compacts the conversation within. A harness that cannot apply
it rejects it when the config loads. It is never ignored, because a variant that runs
uncapped under a "capped" label is a wrong measurement.

| | claude-code | codex | antigravity | opencode | pi | grok-build | delegate |
|---|---|---|---|---|---|---|---|
| mechanism | `CLAUDE_CODE_AUTO_COMPACT_WINDOW` in the CLI environment | thread config `model_context_window` | rejected | rejected | rejected | `context_window` on the generated model entry in `$GROK_HOME/config.toml` | rejected |
| accepted range | 100000-1000000 | 32768 and up | | | | 32768 and up | |
| when compaction starts | when the context approaches the window | at 90% of the window (Codex's default auto-compact limit) | | | | the CLI's auto-compaction, driven by the window | |
| above the model's own window | capped to the model's window by the CLI | capped to the model's catalog maximum by Codex | | | | not capped by coder_eval | |
| unset | the model's full window: a host `CLAUDE_CODE_AUTO_COMPACT_WINDOW` is blanked | the host's Codex config: a `model_context_window` in `$CODEX_HOME/config.toml` still applies | | | | the model's catalog window (a custom model defaults to 200000) | |

- **claude-code**: the environment variable outranks `--autocompact` and every settings
  scope, so a host or project `autoCompactWindow` cannot change the cap. Setting
  `claude_settings.autoCompactWindow` together with `context_window` fails at load when
  `claude_settings` is an inline dict; a settings file's `autoCompactWindow` is not read,
  and is overridden the same way. When `context_window` is unset, a host-set
  `CLAUDE_CODE_AUTO_COMPACT_WINDOW` is blanked, so a run recorded as uncapped is never
  capped by the host. This applies to every claude-code run, capped or not.
- **codex**: the value replaces the model's context window, so the hard-cap
  compaction at the usable window (a per-model share of it, 95% for Codex's fallback
  model metadata) also moves. The floor of 32768 rejects a window too small to work in,
  such as a dropped `000` or a YAML `yes`, which would load as 1. When `context_window`
  is unset, coder_eval sets nothing, so a host `model_context_window` in
  `$CODEX_HOME/config.toml` still applies.
- Neither harness reports when the model's own window has lowered the cap. A cap
  above the model's window runs at the model's window.

`agent.tool_output_token_limit` is a related Codex-only knob and is not shared: it caps,
in tokens, each tool output Codex shows the model (default `10000`, passed in the thread
config). Unlike `context_window`, it is set by default, so a `tool_output_token_limit` in
`$CODEX_HOME/config.toml` is overridden; set it to `null` to let the host value apply.
Claude Code caps Bash output with its own mechanism, so the same number does not mean the
same cap there. See [Codex](CODEX.md#tool-output-cap).

## `agent.plugins[].path` accepts different depths per harness

Not a run limit, but the same promise: one task file, three harnesses, same meaning.
This field breaks it silently.

| | claude-code | codex | antigravity | pi | grok-build |
|---|---|---|---|---|---|
| `<path>/skills/<name>/SKILL.md` (plugin root) | **required** | accepted | accepted | accepted | accepted |
| `<path>/<name>/SKILL.md` (bare skills dir) | **loads nothing** | accepted | accepted | **loads, but undetected** † | **loads, but undetected** † |

claude-code hands the value to the SDK as a *plugin directory*, and a plugin's skills
live at `<plugin>/skills/<name>/SKILL.md`. Point it at the directory that directly
parents the skill directories and no skill loads. Codex
(`codex_agent._collect_skills`) and Antigravity (`antigravity_agent._resolve_skills_paths`)
both scan **both** layouts and take whichever actually holds a `<skill>/SKILL.md`.

† Pi and Grok Build use the shared `_plugin_skill_dirs` resolver, whose bare-dir fallback resolves a
bare skills directory to itself and passes it on (`--skill <dir>` on Pi, `[skills] paths` on Grok Build), so the skill *does*
load and the agent can use it. But `skill_triggered` detects engagement by matching a
`skills/<name>/` segment in the read path (`_SKILL_PATH_RE`), which a bare dir lacks — so
an **activation suite** on a bare dir still scores recall 0 even though the skill ran.
Net effect for activation suites is therefore the same silent-0 as claude-code, via a
different mechanism; use the plugin-root shape (lint rule CE045 holds `SKILL_SOURCE_PATH`
to it for exactly this reason).

So `.claude/skills` works on two backends out of three and fails on the third — and
fails without an error. The agent simply is not offered the skill, every positive row
of an activation suite scores 0, and the suite reports recall 0.0. That is
indistinguishable from a skill that never triggers, which is the finding such a suite
exists to produce. It shipped in six documentation surfaces at once for exactly this
reason.

Probe it — but **read the namespace, not the presence**. Claude Code discovers a
project's own `./.claude/skills/` natively, independent of `--plugin-dir`, so run
from a repo root and BOTH commands list the skill: the deeper one only looks
correct. The plugin loaded iff the name carries the root's prefix.

```bash
# Run from a directory that is NOT the skill's own repo root.
claude --plugin-dir /path/to/root        # lists `root:<skill>`  <- plugin loaded
claude --plugin-dir /path/to/root/skills # lists nothing         <- loaded nothing
```

A bare `<skill>` with no prefix is project discovery, not your plugin.

**Write the plugin root.** It is correct on all three, so there is never a reason to
write the deeper form. For `.claude/skills/my-skill/SKILL.md` that is `.claude`.

Note what else that pulls in: a plugin root loads the **whole** plugin, so an
`agents/`, `commands/` or `hooks/` directory sitting beside `skills/` becomes visible
to the evaluated agent as well. Verified — a root holding `skills/probe-beta/`,
`agents/probe-subagent.md` and `commands/probe-cmd.md` offers all three as
`root:probe-beta`, `root:probe-subagent` and `root:probe-cmd`. Pointing a suite at a
repo's `.claude` therefore hands the agent every project subagent, which can answer a
request the skill was supposed to answer. Stage a minimal root when the suite must
isolate one skill.

`SKILL_SOURCE_PATH` — the variable `/coder-eval:check-skill` emits — is held to the
plugin-root shape by lint rule CE045. The rule keys on that variable name only; it is
**not** a statement that other variables may use the deeper form. `$PLUGIN_PATH`, for
one, feeds `experiments/plugin-comparison.yaml`, whose default agent is claude-code,
so the same requirement applies there and is unlinted.

**OpenCode and Pi both honor the *skills* half of a plugin.** OpenCode maps each
local plugin root to its `skills.paths`; Pi maps each to a `--skill <dir>` argument —
both via the same `_plugin_skill_dirs` resolver — so both **can** run activation
suites. A plugin's non-skill assets (agents/hooks/commands/MCP servers) are dropped on
both. See [OpenCode](OPENCODE.md) and [Pi § plugins](PI.md#known-limitations).

## Pi enforces `system_prompt` but not the tool allowlists

- **`system_prompt` is ENFORCED** (`--append-system-prompt`, semantics `append`) — a
  small win over OpenCode, which drops it.
- **`allowed_tools` / `disallowed_tools` are NOT enforced.** Pi's built-in tools are
  lowercase (`bash`/`read`/`write`/`edit`/`grep`/`find`/`ls`), but the shared config
  default (`experiments/default.yaml`) sets Claude-namespaced names
  (`Bash`/`Read`/`Write`/…). Forwarding those to `--tools` would allowlist tools that
  do not exist in Pi and strip the agent of ALL tools — so, like OpenCode (drops them)
  and Codex (forwards `disallowed_tools` without SDK enforcement), Pi ignores them and
  runs with its full native toolset. (Antigravity maps them onto its builtin tools; see
  [Antigravity](ANTIGRAVITY.md).) A task that needs a
  restricted Pi toolset would have to name Pi's lowercase tools — a documented follow-up.
- **`permission_mode` is NOT enforced** — Pi headless print mode auto-runs tools and
  exposes only project-file trust (`--approve` / `--no-approve`), no tool-approval
  mode; the sandbox driver is the isolation boundary (same as Codex/Antigravity).
- **`system_prompt_file` is NOT read** (use inline `system_prompt`), matching
  Codex/Antigravity.
- **Built-in auto-retry.** Pi retries a transient/provider error *internally* (another
  `agent_start` cycle in the same invocation, flagged `willRetry: true`), which the
  harness folds into one turn. The internal retry is bounded by
  `turn_timeout` / `task_timeout`.

Full detail: [Pi](PI.md).

## Grok Build enforces only the web tools and Agent

- **`system_prompt` is ENFORCED** (`--rules`, semantics `append`).
- **`permission_mode`**: `plan` passes `--permission-mode plan`; every other mode passes
  `--always-approve`, because headless approvals cannot be answered.
- **`allowed_tools` / `disallowed_tools` are NOT forwarded as a tool list.** The shared
  default names Claude tools such as `Glob` and `Skill` that have no grok equivalent, so
  `--tools` would remove real tools. Two parts are applied: the web tools (`WebSearch`,
  `WebFetch`) that the lists do not permit are removed with `--disallowed-tools` (a
  refused `WebSearch` also passes `--disable-web-search`), and `Agent` in
  `disallowed_tools` passes `--no-subagents`. `start()` warns about the rest.
- **`system_prompt_file` is NOT read**, as on Pi.

Full detail: [Grok Build](GROK_BUILD.md).

## Web tools follow the tool allowlists on every harness that has a switch

A container network setting cannot stop a search that the model provider runs, so the web
tools must be switched off in the harness. When `allowed_tools` / `disallowed_tools` do not
permit `WebSearch` or `WebFetch`, each harness switches off its own web tools as follows. An
unset or empty `allowed_tools` permits all tools.

| Harness | Web tools | Switched off with |
|---|---|---|
| claude-code | `WebSearch`, `WebFetch` | the SDK's `disallowed_tools`, also under `bypassPermissions` |
| codex | the provider-side `web_search` tool, which both searches and opens pages | `web_search = "disabled"` in the thread config, unless `WebSearch` or `WebFetch` is permitted and neither is denied |
| antigravity | `search_web`, `read_url_content` | the builtin toolset (`CapabilitiesConfig`) |
| opencode | `webfetch`, `websearch`, `codesearch` | `permission: deny` in `OPENCODE_CONFIG_CONTENT` |
| pi | none built in; an extension tool named `webfetch` | `--exclude-tools` |
| grok-build | `web_search`, `web_fetch` | `--disallowed-tools` with the refused native ids; a refused `WebSearch` also passes `--disable-web-search` |
| delegate | runs in the UiPath backend | no switch: the host has no init option for it |

A harness's native name counts as its canonical name, for example `web_search` on Codex. Only
Claude Code enforces a scoped entry such as `WebFetch(domain:example.com)`, so only Claude Code
gets one as written. Every other harness reads a scoped entry as a restriction: a scoped allow
does not permit the tool, and a scoped deny refuses all of it.

The default `agent_judge` runs Claude Code with `bypassPermissions` and an allowlist without
web tools, so it has no web tools.

On opencode, pi and grok-build, the other tools in `allowed_tools` are still not enforced (see
above, [OpenCode](OPENCODE.md) and [Grok Build](GROK_BUILD.md)).

## Tool-result images on Bedrock's OpenAI-compatible endpoint

Bedrock's OpenAI-compatible endpoint rejects an image inside a `role: tool` message with
HTTP 400 and accepts it in a `user` message. Only Grok Build moves such images, through a
local proxy that `agent.tool_images_as_user` controls
([Grok Build § AWS Bedrock](GROK_BUILD.md#aws-bedrock)). For the other harnesses that can
point at that endpoint (Codex, OpenCode, Pi), an image read on Bedrock is not verified:
expect the same HTTP 400 until a run shows otherwise.

## Network modes under the docker driver

`sandbox.docker.network` has the same meaning on every harness: `bridge` gives the container the
full network, `none` gives it no network, and `llm_only` lets it reach only the model APIs and
`egress_allowlist` through a proxy sidecar
([Docker Isolation § Network modes](../DOCKER_ISOLATION.md#network-modes)). A harness works under
`llm_only` only if its CLI honours the `HTTPS_PROXY` variables; one that does not fails closed.

| | claude-code | codex | antigravity | opencode | pi | grok-build | delegate | none |
|---|---|---|---|---|---|---|---|---|
| `bridge` | works | works | works | works (custom image) | works | works | works (custom image) | works |
| `none` | no model API: the turn fails | no model API: the turn fails | no model API: the turn fails | no model API: the turn fails | no model API: the turn fails | no model API: the turn fails | no model API: the turn fails | works |
| `llm_only` honours the proxy | yes | yes | yes | yes (custom image with the CLI) | yes | yes | CLI not in the framework image; untested | no egress needed |
| Verified by | runs R2, R11, R12 (Bedrock); spike S3 (direct) | run R3 (Luna on Azure `CODEX_BASE_URL`) | run R4 | Bedrock and Azure `gpt-5.6-luna` runs (custom image; hosts in `egress_allowlist`) | Bedrock and Azure `gpt-5.6-luna` runs | spike F10 (custom CONNECT proxy, Foundry host only); the coder_eval sidecar run is pending | spike S8 (absent) | — |
| `docker_egress_probe` 9 of 9 | Sonnet 5 on Bedrock | `gpt-5.6-terra` on Azure | `gemini-3.5-flash` | Sonnet 5 on Bedrock (custom image) | Sonnet 5 on Bedrock | not run | not run (no login) | — |

The hosts each harness gets by default, and the harmless `DENY` lines it produces, are in
[Docker Isolation § The derived allowlist](../DOCKER_ISOLATION.md#the-derived-allowlist) and
[§ Expected DENY lines](../DOCKER_ISOLATION.md#expected-deny-lines).

## Reproducing

`tasks/run_limits/` holds one fixture per limit: `max_turns_cap.yaml` asks for more
sequential work than its cap allows, and `turn_timeout.yaml` runs a command that
outlives its watchdog. Run either with `--type claude-code` / `--type codex` /
`--type antigravity` / `--type opencode` / `--type pi` / `--type grok-build` /
`--type delegate` to check a backend against the contract above.

## Related

- [Claude Code](CLAUDE_CODE.md) · [Codex](CODEX.md) · [Antigravity](ANTIGRAVITY.md) · [OpenCode](OPENCODE.md) · [Pi](PI.md) · [Delegate](DELEGATE.md)
- [Task Definition Guide](../TASK_DEFINITION_GUIDE.md) — the full `run_limits` schema
