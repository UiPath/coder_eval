---
description: Review uncommitted changes or a described set of files — simple (one reviewer agent) or full (a lens workflow with evidence checks) — then fix every Medium+ finding
---

## Context

- Current git status: !`git status --short`
- Current branch: !`git branch --show-current`
- Uncommitted changes: !`git diff --name-only && git diff --name-only --cached`

## Your Task

Review the change, then fix every 🟡 Medium and above finding.

Input: $ARGUMENTS

**Mode** — the first word of the input, if it is `simple` or `full`; the rest of the input is
the scope description. With no mode word, use `simple`.

- `simple` — one Opus reviewer agent covers all five lenses. Use it for most changes.
- `full` — the workflow `.claude/workflows/coder-eval-code-review.js`: one agent that turns
  recent fix commits into bug-class probes, one agent per lens, one merge agent, one evidence
  check per Medium+ finding, and two planted canaries (known-false findings) that check the
  verifier. Use it for a change that crosses a layer, touches the execute/grade boundary, the
  process lifecycle, a record, or behaviour that 0.12 also has. It costs about twelve agents.

The review contract — **Finding format**, **False positives** and the five **Lens** sections —
is `.claude/shared/code-review.md`. The checklist and the scale are
`.claude/shared/review-rubric.md` → **Review Principles**, **Review Criteria** (items 1–24) and
**Severity rubric**. Reviewers read both files; do not paste them.

## Step 0: Scope

**If a scope description was given**: use it to find the files — search the codebase, read
recent commits, check git status.

**Else**: review the uncommitted changes (`git diff --name-only` and
`git diff --name-only --cached`). If there are none, review the most recent commit
(`git diff HEAD~1 --name-only`).

Record the diff command that shows the change (`git diff`, `git diff HEAD`, `git diff HEAD~1`,
or `git diff <sha>..HEAD`) and the absolute path of every changed file. Read every changed file
in full.

## Step 1: Automated verification

```bash
make verify
```

If `pyproject.toml` or `uv.lock` is in the diff, also run `make audit`.

**Corpus plan** (about 20 s, no keys): if the skills checkout exists (`$SKILLS_REPO_PATH`, else
`../skills`), plan its corpus the way the nightly run resolves it:

```bash
uv run coder-eval plan $(find "${SKILLS_REPO_PATH:-../skills}/tests/tasks" -name '*.yaml') > tmp/corpus-plan.txt 2>&1; echo "exit=$?"; tail -1 tmp/corpus-plan.txt
```

The corpus plans with `0 error(s)` and exit 0. A non-zero exit or an error count above 0 is
not a gate failure: give it to the reviewers as a finding to explain (the **parity** lens). A
refusal of one task file is an error row in the nightly run (exit 1). A `Duplicate task IDs
found` refusal, or a corpus in which no file plans, still blocks the nightly run. If the checkout is absent, record "corpus plan: not
run" in the summary's **Not checked**.

If it fails, report what fails and stop — a review of broken code is premature. Ask the user
whether to fix the failures first or to continue. A red test follows
`.claude/shared/review-rubric.md` → **Red tests**: do not re-run it to get a pass.

Write the **tool summary**: one line per check, `<command> → pass | FAIL (<n>, top 5 with
file:line) | not run: <reason>`, at most 20 lines. The reviewers get it, so that they do not
call unverified code verified. A check that did not run is "not run", never "clean".

## Step 2: Review

### simple

Launch one `Agent` (`subagent_type: "general-purpose"`, `model: "opus"`). Its prompt gives:
the scope, the diff command, the changed files, and these instructions:

> Report only: do not edit, stage or commit. Read `.claude/shared/code-review.md` in full and
> `.claude/shared/review-rubric.md` → **Checker stance** (adopt it), **Review Principles**,
> **Review Criteria**, **Severity rubric** and **Plan-defect classes**. Read every changed file
> in full and the code it calls. Apply each of the five lenses in turn; for each lens, also say
> what it asks for that you could not check (or "none"). Return the findings in the **Finding
> format**, then `Out-of-scope observations`, then `Positives`.

Also paste into the prompt the tool summary (Step 1) and the **Probe safety** line of
`.claude/shared/review-rubric.md` → **Composing a checker prompt**. Follow the other rules of
that section: do not tell the reviewer what to expect or what not to flag.

### full

Call `Workflow` with `name: "coder-eval-code-review"` and `args`:

```json
{ "repoRoot": "<absolute repo root>", "scope": "<scope summary>", "diffCommand": "<diff command>", "files": ["<absolute path>", "..."], "toolSummary": "<Step 1 tool summary>" }
```

Add `"planPath"` when a plan drives the change. Invoking `Workflow` here is part of this
command's instructions; do not ask the user to confirm it. The workflow returns `findings`
(each with a `status`: `confirmed`, `corrected`, `unconfirmed`, or `not verified (low)`, and
the `otherSites` its verifier saw), `refuted`, `outOfScope`, `positives`, `notChecked`,
`missingLenses`, `probes`, `canaries` and `stats`.

- A lens in `missingLenses` was not reviewed: say so, and do not report it as clean.
- A verifier that says "refuted" without quoted refuting code gets `unconfirmed`: the finding
  stays open.
- **Canaries.** If `canaries.confirmed > 0`, the verifier confirmed a known-false finding: say
  so first in the summary, and read every `confirmed` verdict of this run yourself before you
  act on it. If `canaries.planted` is 0 while `canaries.requested > 0`, the verifier was not
  checked: say so.

## Step 3: Verdict ledger

Give **every** finding that a reviewer raised exactly one verdict: `fix`, `false positive`
(with the reason), `defer` (a backlog row), `low — left`, or `user decision` (a
`plan-mandated` finding: the plan prescribed it, so the user rules on it). Do not drop a
finding silently. In full mode, a `refuted` finding is `false positive` with the verifier's
quoted code; an `unconfirmed` Medium+ finding needs your own read before its verdict. A `fix`
covers the finding's `otherSites` too.

## Step 4: Fix Medium and above

Follow `.claude/shared/review-rubric.md` → **Fix Policy** and **Surgical changes**:

- **Logic/correctness bug**: write a unit test that fails first, fix the code, re-run the test.
  If you cannot reproduce it, the verdict is `false positive`.
- **Structural issue** (naming, KISS/DRY, a doc that contradicts the code): fix directly.
- **Harness loop**: for each bug you fixed, apply the rubric's **Harness loop** (a type, a
  test, or an `Rxx` rule with its ADR 0020 decision; else a `docs/design/backlog.md` row).
- **Out-of-scope observations**: a real one gets a backlog row; drop the rest.

Low stays informational. After the fixes, re-run `make verify`. If you fixed anything, commit
it (e.g. `fix: code review fixes for <change>`).

## Step 5: Summary

```
## Code Review Complete

### Review Metadata
- Timestamp: <`date -u +%Y-%m-%dT%H:%M:%SZ`>
- Git SHA: <`git rev-parse HEAD`>
- Branch: <`git rev-parse --abbrev-ref HEAD`>
- Mode: <simple | full>
- Scope: <uncommitted | described "<input>" | last commit>
- Not checked: <what a lens could not check, and the missing lenses — or "none">
- (full) Canaries: <refuted>/<planted> refuted — or "verifier unchecked"; probes: <names | none>

### Scope
- Files reviewed: (list)

### Automated Verification
- make verify: passed / failed (details)
- Corpus plan: <N replicates, M errors | not run>

### Findings
- 🔴 Critical / 🟠 High fixed: (count + brief descriptions)
- 🟡 Medium fixed: (count + brief descriptions)
- Deferred to the backlog: (count + rows)
- 🔵 Low / informational: (count)
- False positives: (count + one reason each)
- User decisions (plan-mandated): (count + each finding, with your recommendation)
- (full) Workflow stats: raised per lens / merged / confirmed / corrected / refuted / unconfirmed

### Suggested Next Steps
- (🔵 findings worth revisiting)
- (runs that the review could not replace: the Windows job, docker, a live case, a corpus plan)
```
