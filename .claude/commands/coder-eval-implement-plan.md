---
description: Implement an approved coder_eval plan phase by phase with risk-scaled per-phase review, then a final code review; with `isolated`, each phase is implemented in a clean subagent context
argument-hint: <plan-file-path> [isolated]
---

## Context

- Current git status: !`git status --short`
- Current branch: !`git branch --show-current`
- Recent commits: !`git log --oneline -5`

# Implement Plan

Implement an approved plan produced by `/coder-eval-create-plan` phase by phase, verifying and reviewing each phase before moving on, then run one cross-cutting review of the whole change. The plan is your contract: it carries, per phase, a **Risk** tag, a **Read map**, **Changes**, **Edge Cases**, **Tests to Write**, **Tests to Run** (scoped commands), and **Acceptance Criteria**, plus global `Baseline:` and `Source:` lines, **Requirements Coverage**, a **Master Acceptance Checklist**, **Patterns to Mirror** (real code snippets), and a **Confidence Score**. Drive off those — do not re-derive what the plan, `CLAUDE.md` and `docs/design/architecture.md` already specify. A plan that lacks one of the newer parts (`Baseline:`, `Source:`, Read map, Interfaces, Requirements Coverage) is older than that part: skip the step that reads it and say so in the pre-flight block.

The arguments are: $ARGUMENTS

The first argument is the plan path. If no plan path was provided, ask for one. The second argument sets the mode:

- **Default mode** (no second argument): you implement, verify, review and commit every phase in this session.
- **Isolated mode** (the second argument is exactly `isolated`): you are the **orchestrator**. Each phase is implemented in its own clean-context subagent; you review and commit. Every rule below applies, and the **Isolated mode** section adds the rules for that split.

## When to use this

This command is for **multi-phase plans** where phases build on each other and the cost of a wrong turn is high. For a single trivial change (one file, a rename, a typo, a one-line fix), skip the ceremony below — make the change, run the relevant scoped test, and stop. Do not spawn sub-agents for work a human would eyeball in ten seconds. (If the plan's Confidence Score is below 7, stop — per `/coder-eval-create-plan` it isn't ready; surface that instead of implementing.)

## The loop

Everything below expands this core loop. Hold it in your head:

```
pre-flight (understand plan + Patterns to Mirror, learn conventions, classify each phase's Risk,
            capture <start-sha>, re-check the plan's numbers, build task list + findings file)
for each phase, in order:
    implement   → write the phase's "Tests to Write" first for new behaviour, then the code
    verify      → Stage 1: the phase's "Tests to Run" + scoped lint must pass
    review      → Stage 2: spec-compliance, then (risk-scaled) quality
    commit      → conventional message with a progress counter
completion (full diff, Master Acceptance Checklist, make verify)
final review of the whole change → fix → harness loop → clean up → summary
```

In Isolated mode, a subagent does **implement** and **verify** for a phase; you do **review** and **commit**.

Complete one phase fully before starting the next. Stay within the plan's scope — do not refactor or extend beyond what it specifies.

**The plan is the unit of work, not the phase.** Run from pre-flight to the final summary without
handing the turn back: do not stop at a phase boundary and do not stop to report progress. A phase
report is a line in your eventual summary, not a reason to stop.

**One phase at a time in the tree.** While a review sub-agent runs, do only read-only preparation
for the next phase: read its Changes, its Affected Files and the Patterns to Mirror tagged for it.
Do not edit a file for phase N+1 until phase N is committed. The commit stages by file, so it cannot
split two phases' edits to one file, and the reviewer reads the files you would be changing.

Stop only for something a wrong guess makes expensive: data loss, a decision that changes the
plan's shape, or work you would have to undo. Everything else you decide yourself — a docs
convention, a naming choice, a lint-rule scope, anything reversible in one commit — and you record
it in the findings file as a **Decision line** (**Findings file**). When you can already name the
option you would recommend, that is the signal to take it rather than ask: asking costs a
round-trip and the recommendation was the answer.

---

## Pre-flight

Do all of this once, before writing any code or launching any phase subagent:

- **Check readiness.** Read the plan's Confidence Score; if it's below 7 (or the plan carries a "not ready" warning callout), stop and surface it — don't implement.
- **Determine the resume point from the ledger.** The findings file (`<plan-dir>/<plan-basename>-findings.md`) is the ledger. If it exists and its first line is `# Findings — plan: <this plan's path>`, a phase is done exactly when the file has its `Phase N: complete (…)` line. The first phase without one is where you start. If its first line names a different plan, or it has no such line, it is not this plan's ledger: stop and ask, because a guess here repeats or skips committed work. Use the plan's checkboxes and the `N/M` commit counters only as a cross-check: a counter is not unique to a plan, so a `2/5` commit can belong to another plan. When the cross-check disagrees with the ledger, report it before Phase 1. If all phases are done, go directly to **Completion** and **Final review**. If the start is past Phase 1, follow **Resuming** first.
- **Classify each phase's Risk now**, so the announce and the review depth carry a concrete value. Use the plan's per-phase `Risk:` tag when it ships one; otherwise classify with the **Risk triggers** in `.claude/shared/review-rubric.md`. A spike phase is **High** by convention. **A Low tag never lowers the review:** check each Low phase's Changes against the triggers too; if one applies, treat the phase as High and write a Decision line. A planner has a reason to under-tag, because High phases lower the Confidence Score.
- **Check the plan is still current.** If the plan has a `Baseline:` line, run `git diff --stat <baseline>..HEAD -- <every path in Affected Files & Modules>`. Line shifts and unrelated edits: note them, and anchor on symbols, not line numbers. If code that a phase's Changes depend on has moved or changed shape, adapt the phase to the code as it is: keep the plan's intent, mirror the current shape, and write a Decision line that names the commit that moved it. Use the **Mismatch Format** only when no reading of the plan's intent survives.
- **Capture the start commit** (`<start-sha>`, the final-review reference point) — it must sit **before the first phase's work**, not at current HEAD. Fresh run (start = Phase 1): `git rev-parse HEAD`, written as the ledger's second line, `start-sha: <sha>`. Resuming: read it from that line; never derive it from the commit counters. If the ledger has no `start-sha:` line, ask the user for the pre-work SHA rather than guessing. This keeps the completion suite and final review covering **all** phases, not just the resumed ones.
- **Read everything, fully.** The plan (including its **Patterns to Mirror**), the originating ticket/issue, and every file in **Affected Files & Modules** — read those files completely (no limit/offset). The Patterns to Mirror snippets are how this codebase does it; mirror them, don't invent.
- **Learn the conventions.** Read `CLAUDE.md`, `.claude/shared/review-rubric.md`, and the sections of `docs/design/architecture.md` the plan cites, and **follow them exactly** — CLAUDE.md is the source of truth for the build, the layers and the living files; `architecture.md` for the layer contracts; the shared rubric for Risk triggers, the Severity rubric, the Fix Policy, the Harness loop, and the Review Criteria. When the plan and these conventions conflict, resolve it the way **The loop** says: decide it yourself unless a wrong guess is expensive, and use the **Mismatch Format** only when it is.
- **Honour the plan's settled calls.** A `Decided:` line, and `decided <evidence>` in Requirements Coverage, is a call the planner made: implement it, do not reopen it. One that contradicts the code is a plan-vs-code conflict (the Mismatch test). Where the plan is ambiguous or contradicts itself, the plan's `Source:` decides; write a Decision line.
- **Pin the cross-phase names.** For each `Interfaces:` line, write `Phase K → Phase N: <name> <signature>` in the ledger's pre-flight block. Before the consuming phase starts, grep that the producing phase's commit defines that name with that shape; on a mismatch, follow the code that exists and write a Decision line.
- **Read the plan skeptically.** Look for contradictions, gaps, steps that conflict with the current code, or stale assumptions (the codebase may have moved since the plan was written). Resolve minor gaps yourself (prefer the plan's intent over its letter) and record each as a Decision line in the ledger. For a real conflict — a step that is impossible or would break existing behaviour — stop and use the **Mismatch Format**. A bug caught now is far cheaper than one caught mid-implementation.
- **Estimation sanity check** — scan for structural red flags (flag, don't reorganise): a phase whose Changes say "and" more than twice (likely needs splitting); a phase with no testable success criteria (ambiguous); a phase that depends on a later phase (ordering error); a phase described as "large" without sub-steps (needs decomposition).
- **Re-check the plan's numbers.** Run every command in the plan's **What was already verified** table and compare the result to what the plan claims. Research goes stale between planning and implementation, and a count the plan states is a count its phases were sized against — a stale one is not a detail to absorb quietly. Report the drift before Phase 1 and treat a changed number as a **Mismatch**. A plan whose claims carry no commands is a plan you re-check by hand for the claims a phase depends on; say in your summary which ones you could not re-run.
- **Inventory the pre-existing dirt.** Anything already modified, staged or untracked is **not yours to commit**: another session may own it. Record `git status --porcelain=v1 -uall` in the ledger's pre-flight block as `Pre-existing dirt:` (or `none`). If a phase must edit one of those files, write a Decision line and name the file in the final summary.
- **Batch pre-flight questions.** If something genuinely needs human judgment (not a codebase lookup, and not a call you could make and record), batch every such question into one message and ask before starting — one round-trip at pre-flight, never one per phase.
- **Set up working state.** Build a `TaskCreate` checklist mirroring the plan's phases, noting prerequisites and each phase's Risk; the task list is a live view, the ledger is the record. Set up the **findings file** alongside the plan — `<plan-dir>/<plan-basename>-findings.md`; do not commit it. **Create it only if absent, with the two header lines from Findings file; if it already exists (a resumed run), read it in full and append — never overwrite prior phases' blocks.** Seed it with pre-flight discoveries ("Module X already does Y — don't reimplement"). Copy the plan's **Open Questions** into it under `### Assumptions to watch`, each with the default you take and the phase it can bite; an Open Question with no default gets one now, as a Decision line.

Once questions (if any) are answered and the task list and findings file exist, begin Phase 1.

## Project invariants (hot list)

The plan's Master Acceptance Checklist and the **Review Criteria** are the full set; `CLAUDE.md` has the complete rules. Keep this short hot list of **cheap-to-violate, expensive-to-catch-late** coder_eval invariants live while coding — these pass typecheck and silently break at runtime or in CI:

- **Records are frozen and versioned.** `schema/` models are `frozen=True` with `schema_version`; YAML-facing models are `extra="forbid"`; discriminated unions use `Field(discriminator="type")`. A record change ships `make generate` and `task_json_view` parity in the same phase.
- **One writer of the run directory.** Filenames and atomic writes live only in `pipeline/run_store.py` and `pipeline/run_layout.py` (R02). Resume reads `store.status(key)`, never evidence.
- **The boundary.** Grading material never enters the execute environment while the agent runs; `Workspace.run` and `Launch.env` take an explicit environment, never `os.environ`; every spawn passes `stdin=` (R06).
- **Vendor code stays out of the core.** Kind names only under `harnesses/` and `vendors/` (R07); a plugin imports only the SPI (the import-linter plugin contract, ADR 0020#one-contract-holds-eight); no vendor SDK dependency in `coder_eval`; a harness or criterion registers through its SPI entry-point group with a contract / checker entry.
- **Unmeasured is `None`** (R04); `Score` is matched exhaustively, never `or 0` (R03); no timing literal outside `kernel/timing.py` (R05); a timeout is runner state, never an exception the design relies on.
- **Ripple completeness.** Adding/removing/renaming a record field, config key, or CLI flag means tracing every reference — `tasks/`, `experiments/`, `experiments/default.yaml`, `.claude/commands/`, the generated docs, `task_json_view`. The CLI surface snapshot (`tests/unit/cli/snapshots/cli_surface.json`) changes only on purpose.
- **Config merge.** A new list field that must concatenate across the layers is an `AppendField` (every other field takes its type's default strategy); the corpus validates unchanged and the plan snapshot changes only on purpose.
- **Prose holds no date and no history** (ADR 0001#prose-holds-no-calendar).
- **A decision is an ADR** under `docs/adr/`, written before the code; a live or spike test calls **the low-cost model of its kind (`tests/live/models.py::LIVE_MODELS`), never Opus** (cost) — that constrains the model *under test*, not the model you are.
- **A spike phase** (tests under `spikes/` with `live`/`docker` markers) is implemented like any other: its tests are its code, its exit is the ADR decision and its measured results, reviewed for completeness rather than code quality; `spikes/` is untracked (git ignores it) and outside ruff, pyright, coverage and the size budget.

## Reference blocks

The **Risk triggers**, **Severity rubric**, **Fix Policy**, **Surgical changes**, **Harness loop**, **Review Principles** and **Review Criteria** live in `.claude/shared/review-rubric.md` (the single source of truth — read it once at pre-flight and keep it open). The blocks below are specific to this command and defined inline.

### Mismatch Format

For a conflict that clears the stopping bar above — expensive to undo, or a change to the plan's
shape — stop, do not improvise around it, and present:

```
❌ Phase <N> blocked

Issue in Phase <N>:
Expected: [what the plan says]
Found: [actual situation]
Why this matters: [explanation]

How should I proceed?
```

### Reading the codebase

Every tool result stays in your context. Read narrowly, but never at the cost of a complete answer:

- **The phase's `Read map:` first.** Read those ranges (find the symbol with `grep -n` if the line moved) before you search the tree. If the map is wrong or misses context you needed, say so in your report.
- **A file you will edit:** read it completely (no limit/offset) before the first edit.
- **A file you need only as context:** find the place with `grep -n`, then read the imports and the module docstring (about 40 lines) and the range you need, at most about 150 lines per read.
- **A completeness check stays complete.** Every reference to a renamed key, every user of a widened `Literal` or enum, every count pin: list them all with `git grep -l`, never cut with `head`.

### When you get stuck

Never repeat an approach that already failed.

1. **Diagnose** — read the relevant code, find the root cause, apply a targeted fix. Check if the codebase evolved since the plan was written; check the layer contract if an import fails; check the `CHECKERS` map or the SPI entry-point group for a new criterion or harness.
2. **Different approach** — if (1) failed, try a fundamentally different one; use sub-agents for parallel investigation if you can launch them.
3. **Question the plan** — if (2) failed, challenge the step's assumptions: is the step itself right? does something upstream need to change first? is this solved elsewhere in the codebase (mirror it)?

After 3 failed attempts, stop and escalate:

```
Stuck on Phase [N] after 3 attempts:
Attempt 1: [tried] → [result]
Attempt 2: [tried] → [result]
Attempt 3: [tried] → [result]
Root cause (best understanding): [...]
Options considered: [...]
How should I proceed?
```

**If you break the build mid-phase:** `git diff` to see what changed → `git stash` → run the previous phase's **Tests to Run** to confirm the last commit is clean → `git stash pop` and fix carefully. If the pop can't be reconciled, `git restore .` and redo the phase from scratch.

### Findings file

The findings file is the ledger: the cross-phase memory and the only progress record that survives
a compaction or a new session. Trust it and `git log` over your recollection. It starts with two
header lines:

```
# Findings — plan: <plan path, repo-relative>
start-sha: <full SHA of the commit before Phase 1>
```

After each phase, before committing, append a block:

```
## Phase <N> — <title>
- <key name introduced: model, criterion, function, constant, registry key>
- <anything Phase <N+1> must respect that isn't obvious from the code>
- Stage 1 totals: <files / tests per scoped run>
- RED: `<test command>` — <one-line failure excerpt>   (one per new test file — see Implement)
- Review counts: C/H N · Medium N · Low N · Gaps N · Plan defects N
```

3–8 bullets, plus the totals, RED and counts lines. Later phases rely on it, not your context window. `Plan defects` counts the findings labelled `plan-mandated`. A later scoped run that reports **fewer** tests than the recorded totals, with no deliberate deletion, means work was lost: stop and investigate.

Each decision you take on the user's behalf — a plan gap you resolved, a deviation from the plan,
a finding you chose not to fix — is one line, in the phase block where you took it (or under a
`## Pre-flight` or `## Final review` block):

```
Decision: <what you decided> — <why> — <what it costs if wrong>
```

Right after the phase's commit, append its completion line. Write it only when the phase's Tests
to Run passed on the committed code:

```
Phase <N>: complete (commits <base7>..<head7>, tests: <Tests to Run command> → <its last output line>)
```

`<base7>` is the head of the previous completion line, or `start-sha` for Phase 1. Resume starts
from these lines (**Resuming**).

Maintain a running `### Harness candidates` list here for the harness loop, a running `### Out-of-scope observations` list (**Surgical changes**), and, for a phase that re-expressed existing behaviour, a `### Invariants carried` list under that phase's block; none of these, the Decision lines or the completion line counts against the 3–8 bullets. Move the file to `c/done/` only after the final summary is written (**Final review**, step 8).

### Harness loop (close-in-session)

**Defined in `.claude/shared/review-rubric.md` → "Harness loop"** (read it). It is the promote-or-defer rule for converting a review finding into a structure or a permanent `Rxx` lint rule with its ADR (or deferring it as a row in the backlog table in `docs/design/backlog.md`).

Per phase, just note candidates in the findings file's `### Harness candidates` list — don't interrupt phase flow to build guards. The promote-or-defer pass runs once, in the final review. The final summary reports **closed vs deferred** counts.

---

## Per-phase execution

### Implement

Write the code for exactly this phase's **Changes**, mirroring the plan's **Patterns to Mirror**, following the **Fix Policy**'s test-first rule for new behaviour: write the phase's **Tests to Write** first, watch them fail for the right reason, then implement. Read the code by the **Reading the codebase** rules. Keep every edit inside the rubric's **Surgical changes** limits. Update the plan's checkboxes as you complete its steps.

**Record the RED.** For each new test file, write one `RED:` line in the phase's findings block: the command and a one-line excerpt of the failure. A valid RED is an assertion failure in the named test; an import or collection error, zero tests collected, a fixture failure or a different test failing is not a RED. A test that passes before the implementation exists is a finding about the test: fix it first. Exceptions:
- A test the plan marks `structural` (wiring only: an entry point registered, a name exported), in a Low-risk phase: `RED: n/a — structural`. A logic, lifecycle or boundary test always records its RED.
- Coverage that the plan defers to a later phase: `RED: deferred to Phase <K> per plan`.
- A spike phase, or a change to a prompt asset under `.claude/` or `plugins/`: `RED: n/a — <spike | prompt wording>`.

#### Re-expression invariants

**A change that re-expresses existing behaviour lists that behaviour's invariants first.** This covers a rewrite, a refactor, and a reimplementation against new types — anything where a source already does the job and the replacement is not a verbatim copy. Before you write the replacement, open the source and list what it holds beyond its happy path: validators, assertions and post-conditions; range, finiteness, empty-collection and sentinel guards; every branch of its error handling, and which exception types each branch catches; state that accumulates or latches across a loop, rather than the last value it saw; the order its steps must run in, where the order carries meaning.

Keep the list in the findings file under `### Invariants carried` in this phase's block. When the replacement is written, walk the list and say, for each entry, where it lives in the replacement or why it does not apply to it. A verbatim copy carries all of this for free; a re-expression drops whatever no test names, and what it drops typechecks clean.

### Verify — Stage 1: computational checks

Run first; nothing inferential happens until this is clean.

- Run the phase's **Tests to Run** and confirm its **Acceptance Criteria** — they're in the plan, with scoped `uv run pytest …` commands. These are scoped on purpose: do **not** run the full `make test` / full `make typecheck` per phase — those are reserved for completion and recovery.
- **Lint the phase's changed files (scoped).** Run `ruff check` (and `make lint` for the custom Rxx rules if the phase touches a guarded pattern) over only this phase's changed files. Stage 1 is the *only* automated gate on a Low-risk phase (no independent reviewer).
- **Then run the targets for what you changed** — the plan's list cannot foresee every file you touch. For each changed source file, run its sibling tests (`tests/unit/<layer>/…/test_<name>.py` and the contract tests that import it). When you added or removed a file under a tree that a test walks (an entry-point group, the `CHECKERS` map, `tests/lint/rules/`, `harnesses/`, `tasks/`), run that test too.
- **Fix every failure before Stage 2**, by the rubric's **Red tests** rules (no re-run to get a pass, no added sleep or retry). If a failure is opaque, check the usual suspects: an import that crosses the layer contract (`import-linter`); a record without `schema_version` or not `frozen=True`; `make generate` drift (R09); a filename literal outside `RunStore` (R02); a `0` default for an unmeasured value (R04); a kind name outside `harnesses/`/`vendors/` (R07); a list that must concatenate but is not an `AppendField`; a discriminated union missing `Field(discriminator=...)`; a live or docker test collected under `make test` because its marker is missing.
- **Coverage check:** for each user- or behaviour-facing change, confirm a test exercises the *behaviour*, not just compilation — happy path + invalid-input-per-required-field + error path + boundary (None/empty/missing-file). Flag any untested behavioural path in the phase report.
- **Break the phase's key invariant on purpose — last, and put it back.** Take the one thing this phase exists to protect — the merge's unification, a differential gate, a raise order — undo it in the source (a deleted `sorted(`, a removed layer, a skipped call), re-run the phase's **Tests to Run**, and confirm a test *fails for that reason*. A suite that stays green is a suite that does not sense the invariant, and a gate built to its weakest sufficient form passes every fixture while the thing it guards is broken. Then **restore it with the exact inverse edit, re-run the Tests to Run green, and run `git diff` over that file to confirm the mutation is gone.** Run this as the final Stage 1 step. Record in the phase report what you broke, which test caught it, and the restore confirmation.

### Review — Stage 2: inferential, risk-scaled

Spec-compliance always runs. Quality depth scales with the phase's Risk. If the diff is materially riskier than its pre-flight tag — it crossed a layer, touched the execute/grade boundary, or changed an on-disk record the plan didn't foresee — trust the diff and treat the phase as High. Review sub-agents **report only; they must not edit anything.** Every reviewer prompt follows `.claude/shared/review-rubric.md` → **Composing a checker prompt**: paste the **Checker stance** and the **Probe safety** line, do not pre-judge, and give the implementer's report only as an unverified claim. Before you act on a finding that says something is missing or deleted, check `git status` and the live file: a probe artifact and a real defect look the same in a report.

**Stage 2a — Spec compliance (every phase).** Launch a sub-agent (`Agent`, `subagent_type: "general-purpose"`, `model: "opus"`). Give it the plan path, the phase number/title, the full list of changed file paths and the findings file path; tell it to read each file in full, run no test and no probe, and answer only: *"Is every item in this phase's Changes / Tests to Write / Acceptance Criteria implemented — nothing missing, nothing extra? Does every changed hunk trace to one of these items? Flag reformatting, rewording or refactoring of nearby code that no item asks for. Read the actual code, not a summary. In this phase's findings block, does every Tests-to-Write item have a valid `RED:` line whose failure matches the behaviour the test pins (or a deferral the plan allows)? A missing or invalid RED, or a test that would pass against the pre-phase code, is a gap."* It returns `✅ Spec compliant` or a numbered list of gaps/extras with `file:line`.

**Size floor.** If the phase diff is **2 files or fewer and under 50 changed lines** (generated files excluded), do the 2a check yourself and say so in the phase one-liner (`spec ✅ self-checked (2 files, 31 lines)`). The floor applies to 2a only: a High-risk phase still gets its 2b reviewer.

**Stage 2b — Quality.**
- *Low-risk phase:* you review it yourself against the **Review Criteria** and the lens checks of `.claude/shared/code-review.md` that the diff reaches. No sub-agent.
- *High-risk phase:* launch a second sub-agent (`Agent`, `subagent_type: "general-purpose"`, `model: "opus"`) to read every changed file in full and review against the rubric, returning issues in the **Finding format** of `.claude/shared/code-review.md`, rated by the **Severity rubric**. Tell it to read `.claude/shared/review-rubric.md` (Review Principles, Review Criteria, Severity rubric, Plan-defect classes), `.claude/shared/code-review.md` (Finding format, False positives, and the five lenses — apply each lens to the phase diff) and the `docs/design/architecture.md` section for the layer the phase touches, and paste the **Project invariants (hot list)** into its prompt. For each plan-defect class that the phase can hit, it names the value, the failure path or the early exit where the code records the wrong state — or the line that rules it out. A defect that the plan prescribed is reported labelled `plan-mandated`; it becomes a Decision line (or a Mismatch when it changes the plan's shape), never a silent pass.

On a High-risk phase, **launch 2a and 2b together** — one message, two `Agent` calls. They read the same files and neither writes, so serializing them buys nothing but a round-trip.

**Fix.** Fix 2a gaps and Critical/High/Medium per **Fix Policy** (a logic fix records its `RED:` line). Look at the Lows once, before you fix: fix the few that meet the Fix Policy's **Low promotion** rule (it applies only inside a file the phase already changes) in the same pass, and leave the rest as findings. A Critical/High/Medium you judge a false positive is a Decision line, never a silent drop. Re-run Stage 1, then the **scoped re-review**. **Cycle limit:** if Critical/High issues survive 2 fix-and-review cycles on the same phase, stop and escalate via the **Mismatch Format** — a stubborn issue is usually a design question, not a coding one.

**Scoped re-review — verify the fix, do not re-review the phase.** A fresh full review after a fix audits untouched code again and spends the cycle limit on unrelated findings. Before the fix starts, copy the phase's changed files to `tmp/<plan>-p<N>-r<R>/`; after it, write `diff -ru` of each file against its copy to `tmp/<plan>-p<N>-fix<R>.diff`. 2a gaps: re-check only those gaps. 2b findings: yourself on a Low-risk phase, else an `opus` sub-agent with this prompt (plus the Checker stance and the Probe safety line):

```
You re-review one fix round of Phase <N> of <plan path>. A previous review produced the findings below; a fix was applied. Give each finding a verdict and inspect the fix diff — nothing else. Do not audit code that the fix did not touch.

Findings (verbatim):
<findings, one per bullet>

Fix diff: <path>   Changed files: <list>

Return exactly:
### Finding verdicts
- <finding> — ADDRESSED | NOT ADDRESSED — file:line evidence ("attempted" is not addressed)
### New breakage in the fix diff
- severity · file:line · description   (or "None")
### Out-of-scope observations
- file:line · description   (or "None"; they do not extend the loop)
```

NOT ADDRESSED findings and Critical/High/Medium new breakage are the next cycle's findings. Out-of-scope observations go to the findings file's list.

### Commit

Once 2a is `✅ Spec compliant` and 2b has no surviving Critical/High/Medium:

- Report a one-liner first: `✅ Phase N/M complete — <summary> · spec ✅ · quality: X issues (Y fixed, Z Low skipped, W Low promoted)`.
- Append the phase's **Findings file** block, and note any harness candidate in its running `### Harness candidates` list (the final review promotes or defers it).
- **Commit only this phase's files**, plus the plan file if its checkboxes moved: write the message to a file under `tmp/` and run `git commit -F <msg-file> -- <files>` (`--only` semantics, so a file that another session staged stays out). Then `git show --stat HEAD` must list exactly those files. Never `git add -A`, `git commit -a` or a bare `git commit`: the tree may carry another session's work. The findings file lives beside the plan under `c/`, which is gitignored, so it stages itself out.
- **The pre-commit hook stashes every unstaged tracked change while it runs `make check lint`**, then puts it back. During a commit, do not edit files and do not run a test or a reviewer that reads the tree. An untracked test file of a later phase stays in the tree and `make lint` collects it: move it to `tmp/` for the commit, then put it back. A commit that fails on `.git/index.lock`: check the lock twice a few seconds apart and retry the commit; do not delete a lock while a git process is alive.
- **Check that only this run moved HEAD.** Before each commit, `git log --format='%h %s' <start-sha>..HEAD` must show only this run's commits. On a foreign commit, record it in the ledger and continue; build later file lists from this run's own commits, not from `<start-sha>..HEAD`.
- Commit on `main` with a conventional message and a progress counter, e.g. `feat(criteria): 2/5 — add import_check criterion`. One commit per phase, reflecting reviewed code. Never commit broken or partially-verified work. Do not skip hooks the project requires.
- In the same step as the commit, append the phase's `Phase <N>: complete (…)` line to the findings file (**Findings file**). A phase without that line is not done, whatever the checkboxes and the commits say.
- Update the task list via `TaskUpdate`.

---

## Review Criteria

Used by every quality review (per-phase Stage 2b and the final review). **Defined in `.claude/shared/review-rubric.md`** — the **Review Principles** (KISS/DRY/simplicity/CLAUDE.md-adherence) plus the **Review Criteria** checklist (the seven rules of arch#seven-rules-shape-every as review questions, ripple completeness, record integrity, the layer contract, untrusted-prompt framing, NaN guards, `extra="forbid"`, …). Read both sections there; do not work from memory. The per-phase review also reads the `docs/design/architecture.md` section for the layer the phase touches.

## Resuming

When the ledger's completion lines put the start past Phase 1:

- **Confirm a clean start.** Run the most recently completed phase's **Tests to Run** (or `make verify`); spot-check that its committed work is intact. Re-verify earlier phases only if something looks inconsistent.
- **Read the findings file** in full — it holds the prior phases' blocks and Decision lines; read and append, never overwrite.
- **Check the commits the ledger names.** Each `<base7>..<head7>` range of a completion line exists in `git log`. A phase whose commit exists but whose completion line is missing was interrupted between the commit and the line: run its Tests to Run, and append the line if they pass.
- **Reconcile any uncommitted leftovers** from an interrupted phase (`git status`, read the files): keep a trustworthy partial start, or `git restore`/remove stale half-work so you don't silently build on it.
- **Confirm `<start-sha>`** from the ledger's second line is an ancestor of the Phase 1 commit (`git merge-base --is-ancestor <start-sha> <phase-1-head>`), so the completion suite and the final review still cover every phase.

---

## Isolated mode

Use this section only when the second argument is `isolated`. Each phase is **implemented** in its own subagent with a clean context — no carry-over of prior phases' implementation detail.

**Division of labour (subagents cannot spawn subagents in this environment).** A subagent has no `Agent` tool, so it **cannot** run the review sub-agents. Therefore:
- The **implementation subagent** implements one phase, runs **Stage 1** until green, appends its findings block, and returns the list of changed files. It does **not** review and does **not** commit.
- **You, the orchestrator**, run **Stage 2a** and **Stage 2b** by launching review sub-agents, drive any fixes through a **fix subagent**, then **commit** the phase. Reviews return short findings (not file contents), so your context stays thin and the isolation holds.

A subagent has **neither this conversation nor `CLAUDE.md` in context**, so compose every subagent prompt to be self-contained. Point it at `.claude/shared/review-rubric.md` by path and name the sections it must read — do not paste the rubric. Paste only the blocks defined inline in this file. The **findings file** is the only cross-phase memory. The **Harness loop** is an orchestrator concern; do not paste it into a subagent.

For each uncompleted phase, in order, complete 2a–2f before the next phase.

**2a. Announce.** `▶ Phase N/M: <title>  (Risk: <Low|High>) — implementing …`

**2b. Implement (subagent — clean context).** Launch `Agent`, `subagent_type: "general-purpose"`, `model: "opus"`, with the prompt below. Fill in every `<…>` placeholder and paste each «PASTE» block from this file.

```
You are implementing Phase <N> of <M> of a coder_eval plan. You have a clean context — read the files named below before doing anything else. You IMPLEMENT only; you do NOT review and do NOT commit — the orchestrator handles those after you return.

Repo root: <abs-repo-root>
Plan file: <absolute-path-to-plan>
Findings file: <absolute-path-to-findings-file>  (read first — cross-phase context from prior phases)
Phase to implement: Phase <N> — <phase title>   (Risk: <Low|High>)
Patterns to Mirror: <pointer to the plan's Patterns to Mirror section / the snippets relevant to this phase>
Starting git SHA (reference): <start-sha>
<If resuming an interrupted phase: "Uncommitted partial work for this phase already exists on disk — reconcile with it, do not blindly recreate. Specifically: <files>.">

## Your Task
1. Read the findings file (if it exists) fully — decisions and key names from prior phases you must not contradict.
2. Read the plan file fully; read `CLAUDE.md` at the repo root fully; read `.claude/shared/review-rubric.md` sections "Review Principles", "Review Criteria", "Fix Policy" and "Surgical changes"; read the sections of `docs/design/architecture.md` this phase cites. CLAUDE.md is the project's source of truth.
3. Read every file in this phase's Changes / Affected Files completely (no limit/offset) before editing.
4. Implement ONLY Phase <N>. Do not touch a later phase. Stay within the plan's scope.
5. Follow the Implement and Stage 1 protocol below; read the code by the Reading the codebase rules, starting with this phase's Read map. Apply the Fix Policy to any bug you hit.
6. Tick the plan's per-phase checkboxes as you complete steps (Edit).
7. Append a Phase <N> block to the findings file in the format below, with a Decision line for each decision you took. Do NOT write the `Phase <N>: complete` line — the orchestrator writes it after the commit.
8. Do NOT commit. Leave your work in the working tree. Use read-only git only (`status`, `diff`, `log`, `show`, `rev-parse`): a killed index-writing git command leaves an `index.lock` that blocks every commit. Report an `index.lock`; do not delete it.
9. Return the report at the end (see Reporting).

Cross-phase names: <this phase's rows from the pre-flight block, or "none">

«PASTE: Implement»
«PASTE: Reading the codebase»
«PASTE: Project invariants (hot list)»
«PASTE (only when this phase re-expresses existing behaviour): Re-expression invariants»
«PASTE: Verify — Stage 1: computational checks»

Stage 1 is the ONLY verification you run. Do not return until it is clean. Never return with the invariant mutation in the tree: you do not commit, and the orchestrator commits whatever you leave behind.

If the plan can't be followed as written, stop and return the Mismatch Format. If you get stuck, use the ladder below (you cannot launch sub-agents); after 3 attempts, return the blocked report instead of asking.

«PASTE: Mismatch Format»
«PASTE: When you get stuck»
«PASTE: Findings file»

## Reporting
Return EXACTLY this structure (the orchestrator parses it):
- Line 1 — exactly one status:
  - `✅ Phase <N> implemented` — done, Stage 1 green, no doubts.
  - `⚠️ Phase <N> implemented with concerns` — done and Stage 1 green, but you doubt something; add a `Concerns:` field. Do not silently ship work you are unsure about.
  - `❓ Phase <N> needs context — <the question>` — the plan, the findings file and the code do not give you what you need; say what you read and what answer would unblock you.
  - `❌ Phase <N> blocked — <Mismatch Format or stuck report>`
- `Changed files:` a newline list of every file you created/modified (absolute paths).
- `Stage 1:` the commands you ran, their pass/fail result and the test totals each reported.
- `TDD evidence:` the `RED:` lines you recorded.
- `Read map:` "complete", or what it missed or got wrong.
- `Invariant broken:` what you broke, which test caught it, and the `git diff` proof that you restored it — or why the phase has no single key invariant.
- `Coverage notes:` any untested behavioural path, or "none".
- `Harness candidates:` any rule this phase relies on that no type and no automated check guards, or "none".
- `Summary:` one sentence on what was built.
- `Suggested commit:` a conventional message + counter, e.g. `feat(env): <N>/<M> — <phase title>`.
```

**2c. Review (you launch it).** Run **Review — Stage 2** on the subagent's changed-files list. On a Low-risk phase you read the diff yourself; it is small by definition, so it costs little context.

Handle each status: **✅** → 2c. **⚠️** → check each concern yourself; drive a fix, or write a Decision line that the work stands; pass the rest to the 2b reviewer verbatim. **❓** → answer it from the plan, its `Source:`, the ledger or the code, else decide it (a Decision line); re-dispatch with the answer (`SendMessage` to the same agent if it is still reachable). **❌** → if an untried, intent-keeping alternative remains, re-dispatch with it as a Decision line; else stop (2f). **Never relaunch with nothing changed:** a relaunch adds context, narrows the scope, or proposes a split.

**2d. Fix cycle (you launch it).** If 2a returned gaps or 2b returned Critical/High/Medium issues, choose by the findings' reach. *Local* findings (one or two files, none Critical, no changed name, signature, record or contract that another file uses): launch a fresh **fix subagent** (`Agent`, `subagent_type: "general-purpose"`, `model: "opus"`). *Wide* findings, any Critical, or a finding on the boundary or the process lifecycle: resume the phase's implementer with `SendMessage` and the findings verbatim, because it holds the context; if it is no longer reachable, use a fresh fix subagent. On cycle 2, always a fresh fix subagent, told that a previous attempt did not resolve these findings and given the fix diff. Paste the **Project invariants (hot list)** and the **Probe safety** line into the fixer's prompt and tell it to read `.claude/shared/review-rubric.md` → "Fix Policy", "Red tests" and "Surgical changes". Give it the plan path, the phase, the changed files, and the exact findings to resolve, with the promoted Lows in the same call. It applies the fixes, records a `RED:` line per logic fix, re-runs the phase's **Tests to Run** and the scoped lint until green, and returns the updated changed-files list. Then run the scoped re-review. Use the fix subagent for the non-trivial fixes from the **Final review** too.

**2e. Commit (you).** **Re-verify first — never commit on a subagent's word.** A subagent can report green over a red suite, or a fix it did not write. In the foreground:
1. Confirm the subagent has finished: `git status` is stable and no test process it started still runs.
2. Re-run the phase's new and changed test files yourself, plus `uv run ruff check` over the changed files. The exit code is the authority, not a piped `grep`.
3. Confirm the test totals are not below what the subagent reported.
4. Compare the real delta (`git status --porcelain=v1 -uall` minus the pre-phase state and the **Pre-existing dirt**) with its `Changed files:`. A changed file that it did not report: include it only if it is in the plan's Affected Files (or a test or generated file of this phase) and its diff matches the phase; else leave it out and write a Decision line.
5. Confirm a valid `RED:` line for each Tests-to-Write item; send an invalid RED back to the implementer.

Then follow **Commit**, plus:
- Append the phase's findings block yourself if the subagent's report carries anything it missed.
- **Check the invariant mutation is gone.** The subagent's `Invariant broken:` line names the source it deliberately broke. Confirm that edit is absent from the diff before you stage — it mutates, you commit, and nothing else catches a mutation it forgot to undo.
- **Stage exactly the files the subagent reported** (and the fix subagent's updated list), plus the plan file if its checkboxes moved.
- Use the subagent's `Suggested commit` (adjust the scope or title if needed).

**2f. Handle the result.**
- On `✅` (implemented, reviews clean, committed): output the **Commit** one-liner, `TaskUpdate` the checklist, and go to the next phase.
- On `❌` from the implementation subagent: output the full blocked message and **stop**. Present the issue to the user and wait for guidance.
- If a phase can't be driven clean (cycle limit hit, or 3 failed implementation relaunches): stop and escalate with the attempt log from **When you get stuck**.

**Resuming.** If interrupted-phase leftovers are a trustworthy partial start, keep them and put the "Uncommitted partial work… exists" line in the subagent prompt so it reconciles rather than recreates. Never leave ambiguous half-work for a subagent to silently build on.

---

## Completion

When all phases are done:

- Re-read the whole diff (`git diff <start-sha>..HEAD`) to catch anything missed; fix it if so. If a foreign commit landed, read only this run's own commits.
- **Walk the plan's Master Acceptance Checklist** item by item, ticking each. For its Review Criteria line, open `.claude/shared/review-rubric.md` and check each item number it lists. Flag any you can't verify — don't tick on faith.
- **Walk the plan's Requirements Coverage** table: each row's phase delivered the row's requirement, or the row is Out of scope.
- **Run the full suite:**
  ```bash
  make format    # rewrites files; `make verify` only checks formatting, so this runs first
  make verify    # ruff check + lint-imports + pyright + the lint ladder + the unit suite with the coverage gate
  ```
  `make verify` *is* `check` + `typecheck` + `lint` + `test-cov` + `coverage` (and `test-cov` runs `make test`), so don't run those on top of it. Reach for a single target (`make check`, `make typecheck`, `make lint`, `make test`, `make generate`) only to isolate a failure `make verify` reported. Fix failures by root cause, not by papering over the test.
- **Commit the completion churn.** `make format` and any `make generate` output land in the working tree *after* the last phase commit. Commit them (e.g. `chore: format and regenerate after <plan-name>`) — the final review reads a commit range, so whatever stays uncommitted is invisible to it. Commit only the churn in this run's own files: a format change in a file that another session owns stays out of the commit.
- **Run `make verify` and the final review at the same time.** Note `G=$(git rev-parse HEAD)`, start `make verify` in the background (with `run_in_background`), and start the **Final review** at once: neither result feeds the other. Fix nothing until both are in, because two fixers in one tree race. A red file in `make verify`: re-run it alone once before you diagnose it — a reviewer's mutation probe may have touched the file while the gate read it (rubric → **Red tests** → exception). When both are green, record `Verified-at: <G>` in the ledger. After the final review's fix commits, run `make verify` once more and record the new `Verified-at:`.
- If any phase changed a model field/config key/CLI flag, confirm every ripple reference was updated (task/experiment YAMLs, `experiments/default.yaml`, `.claude/commands/`, the generated docs, the CLI surface snapshot `tests/unit/cli/snapshots/cli_surface.json`).
- Confirm every phase that decided something shipped its decision in the topic ADR under `docs/adr/`.
- Mark the plan complete, then run the final review.

## Final review

One review of the **entire** change — its job is the cross-phase bugs that per-phase reviews can't see: integration between phases, overall consistency, anything only visible with the whole diff in view.

1. **Scope it.** `git status`, then `git diff <start-sha>..HEAD` — pre-flight captured `<start-sha>`, so this always covers every phase and there is no narrower fallback. If `git status` still shows changes, commit them (**Completion**) rather than review a range that omits them. Collect the changed files and read them all, fully.

2. **Run the review** as Step 2 of `.claude/commands/coder-eval-code-review.md` describes, with diff command `git diff <start-sha>..HEAD`, the changed files from step 1, the plan as `planPath`, and a tool summary of the gates this run ran (the last Stage 1 results; `make verify: running in the background at <G>`). Use the **full** mode (the `coder-eval-code-review` workflow) when any phase was High; else the **simple** mode (one Opus reviewer). The review contract is `.claude/shared/code-review.md`. Give the reviewer the ledger path too: it judges each Decision line, and a Decision line it disputes is a finding.

3. **Synthesize.** Give every raised finding one verdict (that command's Step 3: fix, false positive with its reason, defer, low — left, or user decision for `plan-mandated`); a full-mode `refuted` finding is a false positive with the verifier's quoted code. If the workflow reports a confirmed canary, read each `confirmed` verdict yourself before you act on it. A `fix` covers the finding's `otherSites`. Add the review's `Out-of-scope observations` to the findings file's list (step 5 handles them).

   ```
   ## Code Review Summary
   ### Critical / High
   ### Medium / Low
   ### Positive Observations
   ### Overall Assessment   (1–2 sentences)
   ```

4. **Fix Medium and above** per **Fix Policy**, plus the Lows that meet its **Low promotion** rule. Leave the other Lows as informational. Re-run `make verify`. If you fixed anything, commit it separately (e.g. `fix: code review fixes for <plan-name>`) — do not amend the implementation commits.

5. **Close the harness loop.** Gather every harness gap surfaced this run: the final review's findings plus the findings file's `### Harness candidates` list. For each, apply the promote-or-defer decision — make it unrepresentable or write the guard now if it's ≲30 min (a type, a unit test, or a new `Rxx` rule + its test + its ADR; commit as its own `test(...)`/`feat(...)` commit), else add a row to the backlog table in `docs/design/backlog.md` (commit the append). Do not let the run end with gaps silently dropped. Treat the findings file's `### Out-of-scope observations` list the same way: add a backlog row for each real problem, and drop the rest.

6. **Record the outcome.** Append this block to the plan file, after the final review and its fix commits; keep the field names, so that later plans can calibrate their Confidence Scores:

   ```
   ## Implementation Outcome — <start-sha>..<final-sha>
   - Mode: default | isolated
   - Confidence at write time: X/10 · Deductions: <the plan's deduction rows, or "none">
   - Mismatches: N · Second fix cycles: N · Phases with any fix: K/M
   - Per-phase review: C/H N · Medium N · Gaps N · Plan defects N
   - Final review Critical/High: N (phase N · cross-phase N · test-only N · plan N) · Medium: N
   - Decisions: N
   ```

   `Per-phase review` sums the phases' `Review counts:` lines. The final review's Critical/High origins: `phase` (one phase's code that its review missed), `cross-phase` (visible only across phases), `test-only` (a test defect), `plan` (the plan prescribed it).

7. **Final summary.** Read the findings file in full again and write the summary from it, not from memory — after a compaction it is the only record. **Decisions I made** is exhaustive: every `Decision:` line in the ledger appears, in the order you took them, with its reason and its cost if wrong.

   ```
   ## Implementation of <plan name> Complete

   ### What Was Built
   - (per phase, what it delivered)

   ### Decisions I Made
   - <what you decided> — <why> — <what it costs if wrong>   (every Decision line, or "None")

   ### Code Review Findings
   **Fixed (Critical/High/Medium):**
   - `<file>:<line>` [Severity] — <bug and fix>   (or "None")
   **Promoted and fixed (Low):**
   - `<file>:<line>` [Low] — <nit and why it was worth the fix>   (or "None")
   **Left as findings (Low):**
   - `<file>:<line>` [Low] — <description>   (or "None")

   ### Test Results
   - Unit / Typecheck / Lint / Coverage / Integration — pass counts or "clean"; each gate not run as `not run — <why>`
   - Verified-at: <sha> (or "none — <which gate is not green>")
   - Not pushed: final SHA `<sha>`; the Windows job, docker and live cases run only in CI or by hand

   ### Files That Were Dirty Before the Run
   - (each file on the Pre-existing dirt list that a phase edited, with its commit — or "None")

   ### Harness Loop
   **Closed this run (N):**
   - `<test/lint file>` — <rule now guarded by a committed test/lint check>   (or "None")
   **Deferred to the backlog in docs/design/backlog.md (M):**
   - <rule> — <why it wasn't ≲30 min to guard>   (or "None")

   ### Suggested Next Steps
   - (follow-ups, known gaps, deferred scope, low-severity items worth revisiting)
   ```

8. **Clean up.** Only after the summary is written, prepend `> COMPLETE <final-sha>` to the findings file, and move the plan, the findings file and the plan's other siblings to `c/done/` (`CLAUDE.md`: a finished plan moves to `c/done/` with its siblings).
