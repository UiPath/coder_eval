---
description: Review uncommitted changes, a described set of files or the whole codebase — simple (one reviewer agent), full (a lens workflow with evidence checks) or axes (a scored 8-axis workflow) — then fix every Medium+ finding
---

## Context

- Current git status: !`git status --short`
- Current branch: !`git branch --show-current`
- Uncommitted changes: !`git diff --name-only && git diff --name-only --cached`

## Your Task

Review the change, then fix every 🟡 Medium and above finding.

Input: $ARGUMENTS

**Mode** — the first word of the input, if it is `simple`, `full` or `axes`; the rest of the
input is the scope description. With no mode word, use `simple`.

- `simple` — one Opus reviewer agent covers all five lenses. Use it for most changes.
- `full` — the workflow `.claude/workflows/coder-eval-code-review.js`: one agent that turns
  recent fix commits into bug-class probes, one agent per lens, one merge agent, one evidence
  check per Medium+ finding, and two planted canaries (known-false findings) that check the
  verifier. Use it for a change that crosses a layer, touches the execute/grade boundary, the
  process lifecycle, a record, or behaviour that 0.12 also has. It costs about twelve agents.
- `axes` — the workflow `.claude/workflows/coder-eval-code-review-axes.js`: one agent per axis of
  `.claude/shared/review-axes.md` (eight axes), bug-class probes, an evidence check of each
  Medium+ finding in batches, two canaries, one merge that also drops a claim that another axis
  refuted, then a score per axis and report files in `tmp/code-review-<ts>/`. Use it for the
  whole codebase (`axes all`), for a large scope, or when you want a score to compare across
  runs. `axis:<list>` in the input (for example `axis:4,6`) selects axes. It costs about 20 to
  30 agents.

The review contract — **Finding format**, **False positives** and the five **Lens** sections —
is `.claude/shared/code-review.md`. The checklist and the scale are
`.claude/shared/review-rubric.md` → **Review Principles**, **Review Criteria** (items 1–24) and
**Severity rubric**. The axes, their anchors and the score are `.claude/shared/review-axes.md`.
Reviewers read these files; do not paste them.

## Step 0: Scope

**If the scope is `all`** (axes mode only): the whole codebase. There is no diff command and no
file list. Record the packages: `ls src/coder_eval/ harnesses/ vendors/ tools/` plus the
top-level files and directories that git tracks (`git ls-files | cut -d/ -f1 | sort -u`).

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

**Axes mode: extra signals.** Also collect these, and route each to its axes (`signals` in the
workflow args, keyed by axis number). A signal that cannot run is "not run: <reason>" in the
tool summary.

| Signal | Command | Axes |
|---|---|---|
| Per-file coverage gaps | the `term-missing` table of the `make verify` output (files under 90%) | 3 |
| Cyclomatic complexity | `uvx radon cc -s -n D src/ harnesses/ vendors/ tools/` | 1, 5 |
| bandit and pip-audit | `make audit` (needs the network) | 4 |
| CodeQL alerts | `gh api repos/UiPath/coder_eval2/code-scanning/alerts -X GET -f state=open --paginate --jq '.[] \| {rule:.rule.id, path:.most_recent_instance.location.path, line:.most_recent_instance.location.start_line}'` | security → 4, control flow → 6, import cycle → 5, test → 3 |
| Corpus plan | the corpus plan above | 8 |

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

### axes

Get the timestamp (`date -u +%Y-%m-%dT%H:%M:%SZ`), the sha and the branch. Call `Workflow` with
`name: "coder-eval-code-review-axes"` and `args`:

```json
{ "repoRoot": "<absolute repo root>", "scope": "<scope summary>", "scopeKind": "all | diff", "diffCommand": "<diff command, for diff>", "files": ["<absolute path, for diff>"], "packages": "<package list>", "toolSummary": "<Step 1 tool summary>", "signals": { "1": "<digest>", "3": "<digest>" }, "meta": { "timestamp": "<ts>", "sha": "<sha>", "branch": "<branch>" }, "axes": [1, 2, 3, 4, 5, 6, 7, 8] }
```

Add `"planPath"` when a plan drives the change. Keep each signal a digest; put the raw tool
output in `tmp/code-review-<ts>/automated/`. Invoking `Workflow` here is part of this command's
instructions; do not ask the user to confirm it.

The workflow returns `scored`, `overall`, `weakest`, `totals`, `findings` (each with its `axis`
and a `status` as in full mode), `refuted`, `reconciled`, `outOfScope`, `positives`,
`coverage` (per axis: what its agent read in full, sampled and did not read), `notChecked`,
`missingAxes`, `whatsMissing`, `harnessLoop`, `summary`, `probes`, `canaries`, `stats` and
`files`. Write each entry of `files` verbatim to `tmp/code-review-<ts>/<name>` (with a short
script for a large map); do not recompute a score. The rules of full mode for `missingLenses`
(here `missingAxes`), a refutation without quoted code and the canaries also apply. For the
whole codebase, an area that no axis read is "not checked", not clean.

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
- Mode: <simple | full | axes>
- Scope: <uncommitted | described "<input>" | last commit | all>
- Not checked: <what a lens could not check, and the missing lenses — or "none">
- (full, axes) Canaries: <refuted>/<planted> refuted — or "verifier unchecked"; probes: <names | none>
- (axes) Report: `tmp/code-review-<ts>/`; scores: the axis table, the overall score and the weakest axis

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
- (axes) Workflow stats: raised per axis / verified / confirmed / corrected / refuted / unconfirmed / dropped at merge

### Suggested Next Steps
- (🔵 findings worth revisiting)
- (runs that the review could not replace: the Windows job, docker, a live case, a corpus plan)
```
