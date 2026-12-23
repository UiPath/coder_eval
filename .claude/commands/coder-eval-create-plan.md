---
description: Create a structured, phased implementation plan for a change in coder_eval, executable from a fresh session by /coder-eval-implement-plan
---

## Context

- Current git status: !`git status --short`
- Current branch: !`git branch --show-current`
- Recent commits: !`git log --oneline -5`
- Baseline: !`git rev-parse --short HEAD`

## Your task

Produce a detailed, phased plan that a **fresh session with no memory of this conversation** can execute via `/coder-eval-implement-plan <plan>` (add `isolated` as a second argument to implement each phase in a clean subagent). The plan is the contract between you and the implementer — it must be self-contained. The implementer drives directly off these parts, so each must be concrete:

- **Per phase**: `Changes`, `Edge Cases`, `Tests to Write` (each with `— catches:`), `Tests to Run` (real scoped `uv run pytest …` commands), `Acceptance Criteria` (verifiable, with checkboxes), a **`Risk` tag** (Low / High — sets the implementer's review depth) and a **`Read map`** (the context ranges it needs).
- **Global**: `Baseline:` and `Source:` lines, `Requirements Coverage`, `What was already verified` (spike results, if any), `Patterns to Mirror` (actual code snippets from this repo, not descriptions), `Design Context`, `Master Acceptance Checklist`, `Confidence Score`.

The input is a feature description, a spec path, a bug list, or a section of a `c/arch-next-*` review.

**`/coder-eval-implement-plan` runs unattended.** It turns each judgement call into a `Decision:` line and stops only for an expensive mistake. So this command is the last point where the user gets a question: settle every question here (step 9), and decide yourself what a source, the code or a spike can decide (**Question admission test**, step 2).

Follow these steps:

1. **Gather input** — If the user references a file, read it in full first. Read the lint ladder (`tests/lint/README.md`), the ADRs under `docs/adr/` the input names, and the parts of `docs/design/architecture.md` it cites. **Number the requirements** `R1…Rn`: each bug-list item, each spec requirement, each distinct ask in a free-text request. The cold read (step 11) traces each one to a phase or to **Out of scope**.

2. **Understand & classify** — Restate the goal in one or two sentences. If there are multiple items, summarize scope and list each. List the assumptions that this restatement makes. When the input can be read more than one way, show the readings and ask with `AskUserQuestion`; do not pick one silently. When a simpler change than the one requested meets the goal, say so before you start research. Then classify:

   | Level | Indicators |
   |-------|-----------|
   | Small | 1-3 files, follows existing patterns, <100 new lines, single phase |
   | Medium | 3-10 files, one new criterion / one CLI flag group / one record field, 2-4 phases |
   | Large | 10+ files, a new layer, harness or cross-layer interaction, 5+ phases |
   | XL | Architectural change, new subsystem, migration of an on-disk contract — split into multiple plans |

   For **Small**, collapse to one phase. For a genuine **XL**, stop now — present the classification rationale and a proposed split, and wait for user confirmation before any further research or planning. Recommend the split with the **fewest plans** that keeps each plan at about 8 phases or fewer, and put it first. Split only where another plan or an external answer must land between the parts; "it is big" and shared files are not reasons.

   **Question admission test** — run it before every `AskUserQuestion`, in every step. A question goes to the user only if **all three** hold:
   1. The input, `CLAUDE.md`, the ADRs, `docs/design/architecture.md` and the code do not decide it.
   2. No spike can decide it, because it is a matter of intent, not of fact.
   3. The options differ in **what the user gets** — a record key, a CLI flag, a default, a refusal message, a 0.12 behaviour the corpus sees, what a run costs — not only in mechanism.

   Otherwise decide it yourself and write `Decided: <choice> — <evidence: file:line / ADR / spike> — <cost if wrong>` in **Scope** or in the owning phase's **Changes**. Do not ask where code lives, reuse versus extract, "what does the code do today", or a question that a project rule already decides (the layers, the seven rules, a type instead of a lint rule).

3. **Research the codebase** — Read all relevant files to understand the current state. Mirror and re-use existing patterns, do not invent. The layers, dependencies down only (arch#system-one-picture and arch#package-layout):

   - `schema/` — frozen, versioned input and output records (`extra="forbid"` on YAML-facing models, `frozen=True` on records, `schema_version` on every file record); the status function; JSON Schema export. There is no facade: import from the submodule that owns the model.
   - `kernel/` — facts, the reducer and its attempt state, the monitor, pricing, `cost_tag`, limits, timing, errors, retry, identities, entry points, the ports (`Workspace`, `LiveVerdict`, `Completion`), `llm/`.
   - `grading/` — the explicit `CHECKERS` map, the judge, scoring, suite grading, live verdicts.
   - `env/` — the `Environment` protocol (local, docker), workspace builder steps, the `Workspace` protocol.
   - `harness/` — `TurnRunner`, `AdapterSession`, `DialogDriver`, the simulator. Built-in harnesses are SPI packages under `harnesses/`; UiPath code lives in `vendors/uipath/`.
   - `pipeline/` — `execute`, `grade`, `publish`, `RunStore` (the only writer of the run directory), resume.
   - `reports/`, `cli/` — renderers over `run.json`; Typer signatures over `RunOptions`.
   - `tests/lint/` — the lint ladder (the `R` rules; the list lives in `tests/lint/README.md`).

   Two rules for this repository:
   - **The fixtures under `fixtures/legacy/` are the 0.12.7 records `migrate` and the bridge read; a phase that changes the bridge view names `tests/contract/schema/test_task_json_view_parity.py`.**
   - **A layer is created by the phase that fills it**, not before; a plan does not add empty packages, empty extras or rules without a violation to catch.

   **Every number the plan states carries the command that produced it.** A count, a size, an
   "N of M records" claim, a field inventory or a "this is always set" claim is research output,
   and research goes stale between planning and implementation. Put each one in **What was
   already verified** with one re-runnable command, so the implementer re-runs it instead of
   trusting it. A claim you cannot reduce to a command is a claim you have not verified: write it
   under **Open Questions** as an assumption, and say what breaks if it is wrong.

   Compile findings into **Patterns to Mirror** with actual snippets and `file:line` references, each tagged `APPLIES_TO: Phase N`.

   **Challenge the approach** — with the code read, before you plan spikes: does the requested change meet the stated need? For a bug list, which `file:line` causes each bug, and which bugs share one cause? Fix the cause unless a one-clause reason says why not. Is there one fundamentally different approach, and would we keep the current shape if we started from scratch? A choice that a fact decides is a spike (step 4); a choice that intent decides goes to the user (step 9). Write the result in **Scope** as `Approach:` — the chosen shape, each rejected alternative with its reason, and for a bug list the causes with the R-ids they explain.

4. **Spike when a question is cheaper to answer than to plan around** — If a design question would otherwise become an Open Question or lower the Confidence Score, and a bounded experiment can settle it, run the experiment now, during planning:
   - throwaway code under `spikes/` (never `src/`; git ignores `spikes/`, so it stays local); local before docker; every process it starts killed in a `finally`.
   - Record the result in the plan under **What was already verified** (finding, evidence path, the command that re-checks it, effect on the plan). When a later phase will start from the prototype, copy the parts it needs into the plan, because `spikes/` is not committed. Write an ADR when the result is a decision.
   - A plan may also contain **spike phases**: pytest-shaped checks under `spikes/` with `live`/`docker` markers, whose deliverable is a decision in the topic ADR, with each measured result as one sentence or an Appendix D row of `docs/design/architecture.md` (ADR 0001#each-kind-text-has), and whose Acceptance Criteria read "every check ran and is recorded", never "every check passed" — a failing check is a recorded result.

5. **Think through the design** — Before writing phases, reason explicitly about:
   - Does the phase change an on-disk record (`trajectory.json`, `execution.json`, `grades.jsonl`, `plan.json`, `run.json`, `stream.jsonl`)? Then `schema_version`, `make generate` (JSON Schema and the record docs) and `task_json_view` parity against `fixtures/legacy/runs/` land in the **same** phase.
   - Does it write the run directory? Only the store (`pipeline/run_store.py`, `pipeline/run_layout.py`) may know a filename or perform an atomic write (R02).
   - Does it cross the environment boundary? Grading material (criteria, reference, task dir, dataset rows) never enters the execute environment while the agent runs (arch#two-environments-per-task, ADR 0012#grading-material-absent-while); `Workspace.run` takes an explicit environment, never `os.environ` (R06).
   - Does it add a harness or a criterion? Through the SPI entry-point group, with its `HarnessContract` or `CHECKERS` entry, a `coder_eval.testing` conformance or contract case, and no kind name outside `harnesses/`/`vendors/` (R07), and a plugin imports only the SPI (the import-linter plugin contract, ADR 0020#one-contract-holds-eight).
   - Does it affect the 5-layer config merge? (`experiments/default.yaml` → experiment defaults → task YAML → variant → CLI). A list that concatenates across the layers is an `AppendField`, every other field takes its type's default strategy; the semantics in arch#resolution-plan do not change.
   - Does it take a decision with real alternatives? Then an ADR (`docs/adr/`, one file, edited in place; ADR 0001#adr-written-only-decision and ADR 0001#adr-states-decision-holds) is a phase deliverable, written before the code.
   - Does it change the task or experiment YAML surface? It must not: every file in `tasks/` and `experiments/` validates unchanged (arch#contract-design-keeps).
   - Are there edge cases in process lifecycle (kill, reap, stall, timeout-as-state), retry after side effects, token reconciliation, or `None`-for-unmeasured?
   - Does this introduce new dependencies? Vendor SDKs belong in `harnesses/*` or `vendors/*`, never in `coder_eval` (arch#package-layout). Prefer what's already in the project.

6. **Simplicity & reuse gate (KISS / DRY / SSOT / YAGNI)** — Before writing phases, audit the intended design against the Design Principles in `CLAUDE.md` and resolve tensions *with the user*, not silently:
   - **KISS / YAGNI** — Is any phase introducing an abstraction, config layer, or generality the *current* requirement doesn't need? Is there a simpler shape (a constant instead of a config field, a direct call instead of a new layer, a type instead of a lint rule)?
   - **DRY** — Does any new field type, constant, validation rule, helper, or model duplicate something that already exists here? (You scanned for helpers during research — now decide reuse-vs-extract for each.)
   - **SSOT** — Is each piece of knowledge (record shapes, the status table, the lint ladder, rate cards, default config, decisions) defined in exactly one canonical place (a `schema/` model, `schema/status.py`, `tests/lint/README.md`, `kernel/pricing.py`, `experiments/default.yaml`, `docs/adr/`) and *consumed* everywhere else?

   For each tension where more than one design exists, **decide it by the principles** and write a `Decided:` line: an engineering choice fails the admission test (step 2). Ask only when the two designs give the user different behaviour and no source settles which one they want; put that question in step 9's single round. Record each resolution in **Scope** or the phase's **Changes**, so the implementer inherits the decision.

7. **Harness Impact (feedforward → sensor)** — This project holds invariants first by structure (a type, a protocol, a single writer) and only then by a lint rule (`tests/lint/`, the `R` rules listed in `tests/lint/README.md`). For each phase, ask: *does it introduce a new convention, invariant, or failure mode?* If so:
   - Prefer making it **unrepresentable** (a frozen record, a `Literal`, a protocol with one implementation, a single writer). State that choice in the phase's **Changes**.
   - If no type can hold it, a **computational** sensor: a new `Rxx` rule (+ its test, wired into the runner) **with a decision in ADR 0020** that records the defect it prevents, a Pydantic validator, or a unit test.
   - Reserve **prose** (CLAUDE.md / Master Acceptance Checklist) for invariants that need semantic judgement.
   - If a phase introduces a new invariant but you decide *not* to add a sensor, say why in one clause. Do not silently leave a new invariant prose-only.

8. **Write the plan** — Break work into sequential, independently testable phases. Before writing phases: scan for existing helpers/constants/patterns this work would duplicate — extract rather than copy; if the plan replaces existing functionality, list explicitly what it does not keep and why. Check inter-phase dependencies: what breaks if any two adjacent phases are swapped? Note dependencies explicitly.

   **A phase must earn its gate.** The implementer runs a verify-review-commit cycle per phase, and its cost is mostly reviewer agents, whatever the diff size. So **target 3–5 phases**. Merge adjacent phases in the same layer when the later one has no acceptance criterion of its own ("it still passes" is not one). Split past 5 only for a real order (an ADR decision that the code needs, a `make generate` output that the next phase reads, a risk boundary that keeps one High change out of a large Low diff). When you keep two adjacent Low phases in the same layer apart, write `**Kept separate:** <reason>` under the later one's Risk line.

   **Split, don't shrink.** A phase that claims a requirement delivers all of it. Do not write "v1", "simplified", "minimal", "for now", "placeholder", "stub", "later" or "too complex" as the reason to leave part out. If the work is too big, split the phase or the plan. A part you deliberately leave out goes to **Out of scope** by name with its reason, and its Requirements Coverage row says `partial — remainder Out of scope`.

   **Every gate must be able to fail.** A check that passes whether or not the work was done proves nothing. A `uv run pytest …` or `make` command fails on a non-zero exit, and pytest exit 5 ("no tests ran") is a failure. Any other command (a `git grep`, a count, a script) gets `— fails when: <the output that means failure>`. Each grep or count criterion carries its result at the baseline, measured now: `(HEAD: 3 matches)`. A gate that already passes at HEAD measures nothing; a negative gate ("no `X` remains") must show that `X` exists at HEAD.

   For each phase:
   - **Risk** — tag each phase **Low** or **High** using the **Risk triggers** below. State the trigger in one clause.
   - **Read map** — you have read the context the phase needs; write it down so the implementer does not search again: `**Read map:** <file>:<symbol> (lines a–b) · …`, each range at most about 150 lines. Do not list the files the phase edits (the implementer reads those in full). Cite a symbol, not only a line number, because lines move.
   - **Interfaces** — when a later phase uses a name this phase introduces: `**Interfaces:** Produces <name>: <signature> · Consumes <name> from Phase K`, with the exact spelling.
   - **Fixtures** — name the fixture set the phase is checked against, or say "none".
   - **Edge Cases** — can any new field be `None` (validation *and* implementation must both handle it)? Does any comparison need normalization? Could concurrent environment operations conflict? Then:
     - **Ripple effects**: if a record field, config key, or CLI flag is added/removed/renamed, trace every reference — `tasks/`, `experiments/`, `experiments/default.yaml`, `.claude/commands/`, the generated docs (`make generate`), `task_json_view`. List every file that must be updated.
     - **Forced edits**: list the files that the guards make a change drag along, or the implementer meets them as surprise reds — the CLI surface snapshot (`tests/unit/cli/snapshots/cli_surface.json`), `make generate` output, a test that pins a count or a list (`len(...) == N`), a test that walks a directory or a registry (`rglob`, the entry-point groups, the `CHECKERS` map), the lint ladder rows, the `fixtures/legacy/` parity cases. Give each moved pin its value at HEAD. Each forced file goes in **Affected Files & Modules** and the owning phase's **Changes**.
     - **Allowlist over denylist**: status classification goes through `schema/status.py`; filters use explicit allowlists so a new enum value cannot fall into the wrong bucket.
     - **Shell safety**: any command built via f-string that runs in an environment uses `shlex.quote()` or argument lists — never a bare double-quoted script.
   - **Tests to Write** — listed before the implementation step (the implementer writes the failing test first and records its RED). Each item ends with `— catches: <the concrete break this test goes red on>`. Mark a wiring-only test (an entry point registered, a name exported) `— structural`. Cover: happy path; invalid input (one per required field/enum, as one `@pytest.mark.parametrize` test); error paths; boundary conditions. Pitfalls:
     - Don't hardcode magic values from config files; read the expected value from its source so the test survives config changes.
     - Write at least one test that exercises the exact edge case the feature handles.
     - Live tests use the low-cost model of their kind (`tests/live/models.py::LIVE_MODELS`), never Opus. Live and docker tests carry their markers and never run under `make test`.

   Keep the plan consistent with `docs/design/architecture.md` and the Design Principles in `CLAUDE.md`.

9. **Flag risks and open questions, and settle them now** — Sweep the plan for every question the implementer would otherwise guess at. A fact: settle it with a read-off or a spike. Intent that passes the admission test (step 2): put it in **one** `AskUserQuestion` round with every other such question, each led by your recommendation. Everything else: decide it and write a `Decided:` line. An Open Question stays only if it cannot be settled before implementation, and it names the default the implementer takes. An owner-only step (a sign-off, a credential, a push) is listed as such, never as an implementer acceptance criterion.

10. **Save the plan** — Store the plan to `c/YYYY-MM-DD-<kebab-case-name>.md` (unless the user specifies otherwise). Put `Baseline: <short sha> · tree clean | dirty (<files>)` under the title, and `Source: <spec path(s) | "free text — <one-line restatement>">` under it — the authority that `/coder-eval-implement-plan` uses to decide an ambiguity. Before you save, re-read every Patterns-to-Mirror snippet and every `file:line` from the repo; for a file that `git status` shows as modified, cite the symbol and the grep that finds it. Do NOT implement — produce the plan and wait for approval.

11. **Self-review — a cold read and a simplicity review, in parallel** — Launch two sub-agents in one message (`Agent`, `subagent_type: "general-purpose"`, `model: "opus"`). Give each the absolute plan path, tell it to read the plan in full, and paste the **Checker stance** of `.claude/shared/review-rubric.md`. Tell each to **verify, not only read**: diff the quoted snippets against the repo, run a sample of the Tests to Run commands and the `(HEAD: …)` gates, and check that each `Read map` range shows the symbol it names. Each returns a numbered list of gaps, or "No gaps found" **together with what it ran and what it could not check**.

    **Cold read** — answer these questions:
    - *Approach (first):* "Read the `Source:` and the code, not only the plan. Is there a materially simpler or more direct approach? Does a phase fix a symptom whose cause is elsewhere? An alternative counts only with `file:line` evidence; else say 'approach sound, having checked X'."
    - *Coverage:* "Read the source — the spec in full, or for free text the user's request **verbatim**: <paste it here>; never the plan's own Goal. List each requirement, and check that it maps to a phase whose Changes implement it, or to Out of scope with a reason. Flag a requirement missing from **Requirements Coverage**, a row whose phase does not implement it, a Changes item that traces to no requirement, and scope-shrinking words ('v1', 'minimal', 'for now', 'stub', 'later') whose remainder is not in Out of scope."
    - *Standalone:* "Could you implement every phase from a fresh session with no prior context? Flag anything needing a clarifying question: vague file paths, implied model shapes, unspecified import paths, `file:line` references that do not point at what the plan claims, or steps assuming unwritten knowledge."
    - *Implement-ready (consumed by `/coder-eval-implement-plan`):* "Does every phase have a Risk tag, a Read map, runnable `uv run pytest …` Tests to Run, a Fixtures line, and Acceptance Criteria that are objectively verifiable? Is each Patterns-to-Mirror snippet real code with a `file:line` source? Does every count, inventory or 'always set' claim appear in **What was already verified** with a re-runnable command? Does each Tests-to-Write item have a concrete `catches:` clause? Can each gate fail — a `fails when:` on each non-standard command, a `(HEAD: …)` on each grep or count gate that does not already pass at HEAD? Does each name a phase consumes from an earlier phase appear, spelled the same, in that phase's `Interfaces: Produces`? Re-derive the Confidence Score from its deductions and give your own tally."
    - *Prescribed behaviour:* "Read each phase's Changes and Edge Cases as the spec of the code. For each rule a phase prescribes, check each class of `.claude/shared/review-rubric.md` → **Plan-defect classes**: name the value, path or interleaving where the rule gives the wrong result, with the phase and the sentence. List the classes you checked."
    - *Self-consistency:* "Flag each pair of statements in the plan that cannot both hold — a phase's Changes against Out of scope, an Acceptance Criterion, the Master Acceptance Checklist, a cited ADR; a count stated twice with two values. Quote both sides."

    **Simplicity review** — only this job: "Read the plan and the code it changes. Is the plan DRY, KISS and SSOT against the code as it is (re-read `CLAUDE.md` → Design Principles)? List each place where a phase duplicates existing code (a helper, a check, a model, a constant, a status table), adds a layer, config, empty package or lint rule that the requirement does not need or a type could replace, re-declares a fact that has a canonical home, or keeps a shape that nothing requires. For each, name the existing code (`file:line`) or the simpler shape. Flag Master Acceptance Checklist lines the plan does not touch and snippets no phase uses. Report only what you verified in the code." **Prefer reuse to extraction:** "call the existing helper" is a cheap fix; an extraction changes working code, so take it only when the plan would otherwise add one more copy, and name each call site it touches in a phase's Changes.

    Fix each gap by editing the plan. An *Approach* gap that changes what the user gets goes to the user with `AskUserQuestion`, never a silent rewrite (you are anchored on your own frame). A gap that needs a user decision and passes the admission test: ask; else write a `Decided:` line. If the fixes changed any phase, run the cold read again on the changed phases only (Standalone, Implement-ready, Prescribed behaviour, Self-consistency), and re-score.

12. **Hand off** — End your reply with the plan path, the Confidence Score, the High-risk phase count, and one line that recommends `/coder-eval-implement-plan <path>` or `… <path> isolated`, **because** <one clause>. Prefer `isolated` when the plan has 4 or more phases or large per-phase reads; prefer the default for a short plan whose phases share much state. List every `Decided:` line, one line each, so the user can veto a call before the run starts. Say that the implementation runs unattended, and name each Open Question whose default the user should check first.

## Risk triggers

**Defined in `.claude/shared/review-rubric.md` → "Risk triggers"** (read it) — the single source of truth shared with `/coder-eval-implement-plan`. In short: **High** for new behaviour (a criterion, harness, CLI command or evaluation path), a change to an on-disk record or `run.json`, a change to the environment boundary or the process lifecycle, the config merge or a default in `experiments/default.yaml`, token accounting or pricing, an untrusted-prompt surface, an existing module's behaviour re-expressed in new types, or multi-layer edits; otherwise **Low**.

## Output format

Use this structure for section headings and order. Within conditional sections ("if applicable"), include only relevant items and omit the rest:

```
# <Plan title>
Baseline: <short sha> · tree clean | dirty (<files>)
Source: <spec path(s) | "free text — <one-line restatement>">

## Goal
<one-sentence summary>

## What was already verified
<table: finding | evidence (path) | how to re-check (one runnable command; required for every count, inventory or "always set" claim) | effect on this plan — or "Nothing; no spike was needed.">

## Scope
**In scope:** <bullet list>
**Out of scope:** <bullet list — be explicit about what is NOT being built>
**Approach:** <chosen shape · Rejected: <alternative> — <reason> · Causes: <cause `file:line`> → R<n> (bug lists); 2–4 lines>
**Decided:** <choice> — <evidence: file:line / ADR / spike> — <cost if wrong>   <one line per decision taken without asking>

## Requirements Coverage
| Req | Requirement (from Source) | Src | Implemented in | Note |
|---|---|---|---|---|
| R1 | <quoted or tightly paraphrased> | stated | Phase N — <Changes line> | |
| R2 | <a requirement the input implies but never states> | inferred | Phase N — <Changes line> | decided — <evidence> |
<one row per R from step 1; every requirement appears once; an `inferred` row has a matching `Decided:` line>

## Affected Files & Modules
<flat list of every file created or modified — path and one-line reason>

## Patterns to Mirror

Code patterns the implementer must follow. Actual snippets — not descriptions. Tag each with the phase it serves.

### <Pattern name>   — APPLIES_TO: Phase N
# SOURCE: <file>:<lines>
[actual code]

Include only the patterns actually relevant to the plan.

## Design Context
<narrative covering any of the following that apply:>
- Which layer(s) are affected and what the layer contract allows them to import
- New or changed records in `schema/` (fields, types, defaults, validators; `schema_version` bump; `make generate` output)
- `RunStore` writes and the resume status they affect
- Environment boundary: what enters the execute environment, what the grade environment receives
- Harness or criterion additions through the SPI (contract, tool map, checker entry, conformance case)
- Config merge implications (which layer? a new default in `experiments/default.yaml`? an `AppendField`?)
- New CLI commands or flags (they change `tests/unit/cli/snapshots/cli_surface.json`) vs. a `-D`-only override
- ADR decisions this plan writes (a new decision goes into the topic ADR that owns it; a new ADR only for a new topic)
- New dependencies (justify each; vendor SDKs only under `harnesses/` or `vendors/`)

## Phase 1: <title>

**Risk:** Low | High — <one-clause trigger>
**Read map:** `<file>:<symbol>` (lines a–b) · `<file>:<symbol>` (lines c–d)   <context ranges only; files the phase edits are read in full>
**Interfaces:** Produces `<name>: <signature>` · Consumes `<name>` from Phase <K>   <only when a later phase uses a name this phase introduces; omit otherwise>
**Kept separate:** <reason>   <only when this and the previous phase are both Low in the same layer>
**Fixtures:** <fixture set or "none — <why>">
**What the gate would miss:** <for every parity, differential or snapshot gate this phase builds,
one line naming what it compares AND what a passing run would still not notice. A gate written to
its weakest sufficient form is the one that gets built: "compares the exception class name" earns a
class-only gate, and a reworded or re-ordered message then passes 20 scenarios out of 20. Say
"compare the whole message; these differences are environmental and are masked: <list>" instead.
Write "none — this phase builds no gate" when it builds none.>

### Changes
- <file>: <what changes and why, with enough detail to implement without ambiguity>
- Decided: <choice> — <evidence> — <cost if wrong>   <a phase-local decision, if any>

### Edge Cases
- <specific scenario>: <how it should be handled>

### Tests to Write
- <test description and what it verifies> — catches: <the concrete break, e.g. "an all-None score set gets a mean of 0.0 instead of None">
- <wiring test the phase still needs> — structural

### Tests to Run
- `uv run pytest <specific test files> -v`  (scoped to this phase — name files, not directories; do NOT run the full suite per phase)
- `<any other command>` — fails when: <the output that means failure>

### Acceptance Criteria
- [ ] <observable, verifiable condition 1>
- [ ] <grep/count gate, if any: `<command>` → <expected> (HEAD: <result measured while planning>)>
- [ ] Scoped tests pass (commands in Tests to Run)
- [ ] If this phase changed a record, config key, or CLI flag: every ripple reference updated and `make generate` is clean

## Phase 2: <title>
...

## Master Acceptance Checklist

Do not copy the build targets or the rubric into the plan; name them.

- [ ] `make format`, then `make verify` passes (CLAUDE.md → Build commands)
- [ ] The Review Principles hold (`.claude/shared/review-rubric.md` → Review Principles)
- [ ] The Review Criteria items this plan touches hold (`.claude/shared/review-rubric.md` → Review Criteria): <list the item numbers, for example 2, 10, 11, 22>
- [ ] <a plan-specific check that no Review Criteria item covers, or delete this line>

## Open Questions
- <question>: <why it matters, the options, and the default the implementer takes>   (or "None blocking." plus any owner-only step)

## Confidence Score

**Score**: X/10 — likelihood of one-pass implementation success. **Derive it, do not feel it**: start at 10, subtract the weight of each row below that applies, and list each deduction as a Rationale bullet (`- −1 **Unrun command.** …`). Do not copy the table into the plan. Do not re-tag a phase Low, or merge phases into an oversized one, to avoid a row: take the deduction.

| Weight | Row | When |
|---|---|---|
| −1 | **Unverified snippet** | A Patterns-to-Mirror snippet or a `file:line` was not re-read from the repo while writing this plan |
| −1 | **Unrun command** | A Tests to Run command whose test file exists at the baseline was not run once |
| −1 each | **Open technical unknown** | An unknown that a spike could settle, not spiked |
| −3 each | **Unverified external behaviour** | The plan relies on a vendor CLI, SDK, API or Docker behaving as recalled, not as observed |
| −1 | **Unresolved user decision** | An Open Question would change a phase's Changes if answered the other way |
| −1 | **Long plan** | 6 or more phases |
| −1 | **Many High phases** | More than half of the phases are High |
| −1 | **Untested edge case** | A listed Edge Case has no Tests to Write entry |
| −1 each | **Uncovered requirement** | A requirement maps to no phase and is not Out of scope (fix the plan instead) |
| −1 | **Unwired invariant** | A new invariant has no sensor and no one-clause reason why not (step 7) |
| −1 | **Unfalsifiable gate** | A non-standard command with no `fails when:`, a grep/count gate with no `(HEAD: …)` or one that already passes at HEAD, or a number nobody measured |
| −1 each | **Unlisted ripple** | A forced edit (step 8) missing from Affected Files — 1 per file class (fix the plan instead) |
| −1 | **Guessed contract** | A record key, CLI flag, environment variable, entry-point name or ADR anchor invented rather than taken from the code |

**Rationale**:
- <what is well-understood — and what you verified to know it>
- −<w> **<row>.** <the deduction, and the one thing that would recover the point>

A score below 7 means the plan is not ready. Still save and present it, but add a prominent callout at the very top of the plan file:
`> **Warning:** Confidence X/10 — not ready for implementation. Resolve Open Questions first.`
`/coder-eval-implement-plan` will refuse to start while the score is below 7.
```

Do NOT start implementing. Only produce the plan and wait for user approval.
