# coder_eval code review (shared)

The review contract that `/coder-eval-code-review` (every mode) and the final review of
`/coder-eval-implement-plan` use. The command owns the procedure (scope, gate, fixes, summary);
this file owns what a reviewer looks for and how it reports. The checklist and the scale are in
`.claude/shared/review-rubric.md` → **Review Principles**, **Review Criteria** (items 1–24) and
**Severity rubric**; read them there, not from memory.

The full mode runs each `## Lens:` section below in its own agent
(`.claude/workflows/coder-eval-code-review.js`). The simple mode gives all five lenses to one
agent. The lens names are the workflow's `LENSES` keys: rename both together. The axes mode
gives the finding format, the false-positive list and some lens checks to each axis agent; the
axes are in `.claude/shared/review-axes.md`.

---

## Finding format

```
- [🔴|🟠|🟡|🔵] One-line description   (the rubric's **Severity rubric**)
  - File: `path:line`
  - Evidence: the offending line(s), quoted from a direct Read
  - Trigger: the rubric item number, Principle, lens check or Severity anchor that matched
  - Recommendation: what to do (or `open question`)
  - (Axes mode) Likelihood: `seen` (a test, a check result, a record or an ordinary use shows it),
    `plausible` (a realistic input, host or timing reaches it) or `theoretical` (it needs a state that no
    known caller, input or platform gives). It does not change the severity
  - (Security only) CVSS vector: `CVSS:3.1/...`
  - (When the plan prescribed the defect) `plan-mandated` — still a finding; it goes to the user
```

Cite `file:line` only from a direct Read. Every reviewer adopts the **Checker stance** of
`.claude/shared/review-rubric.md`. Positives go in a separate list after the findings.
A problem in code the change did not touch goes in a separate `Out-of-scope observations`
list, not in the findings.

---

## False positives — do not flag these

- Something that looks like a bug but is not one: read the callers and the types first.
- A pedantic nitpick a senior engineer would not call out.
- What ruff, pyright, pytest or `make lint` reports — the gate runs them.
- Test coverage or documentation in general. A doc, docstring, field description or ADR line
  that contradicts the code **is** a finding.
- A pattern suppressed with `# noqa` or `# type: ignore` that names its reason.
- An intentional behaviour change. **Exception:** a change that a consumer can see (0.12
  behaviour that the skills corpus depends on, a record key, the Evalboard bridge, an
  environment variable, a path) is a finding unless a CHANGELOG line states it.
- A problem in untouched code. **Exception:** the change makes it reachable or wrong (a caller
  of a changed contract, a ripple, a second copy of a changed formula) — that is a finding.

---

## Lens: correctness

Logic in the diff and in what it calls. Rubric items 8, 15, 18, 20, 23.

- **Bug-class probes.** The repository fixed these classes before. Read the recent fix commits
  (`git log -60 --no-merges -E --grep='^fix' --format='=== %h %s%n%b'`, or the probes the
  workflow gives you) and the `## Defects` table of `docs/design/backlog.md`. For each class,
  look for a repeat in the changed code.
- For every new or changed predicate, aggregate, parser or decoder, walk this edge-case table
  and name the input that breaks it: a JSON `bool` read as an `int`; an empty set and an
  all-`None` (unmeasured) set that still gets a mean, a rate or a gate; a directory, a symlink,
  a missing or an unreadable file where a file is expected; a model alias against its dated id;
  a list that only one source fills (an mcp-only allowlist); a value read twice from a clock.
- For a change to a check, a pattern, a filter or a grader, compare it with the base in both
  directions: name an input that newly passes and one that newly fails, and say if each is right.
  Nothing wrong may newly pass, and nothing right may newly fail.
- Each branch of a status or enum match: does a new value fall into the wrong bucket?
- Each new error path: is it raised, returned or swallowed, and does the caller expect that?
- Is a fix covered by a test that fails without it?

## Lens: boundary

The seven rules (rubric items 1–7) plus 14, 16, 19, and the platform.

- **Composition**: for a change at the execute/grade or host/environment boundary, state who can
  read the staged material, as which uid, during which phase. Each file can be right while the
  composition leaks (a `$TASK_DIR` that holds every task's reference; a grade that runs agent
  code as root).
- **Process lifecycle**: spawn, kill, timeout, reap, retry — every handle closed on every path.
- **Windows**: in `env/local.py`, an `adapter.py`, a spawn, the run layout or the workspace:
  `Process.wait` waits for the pipes, not the leader; `taskkill /T` exit codes; a path in shell
  text needs `as_posix()` and quoting; `readlink`/`realpath` return a `\\?\` prefix; a write can
  meet a sharing violation. Flag a Windows-sensitive change that no Windows run covers.
- **Shared host state under `-j N`**: two replicates of one harness on one host share `~/.codex`,
  an interop, an image tag, a counter?
- **Credentials**: a token read once that can expire during a long run or rotate between
  attempts; a secret on a command line or in a log.
- **Seams**: where the change edits one side of a contract, read the other side and say where
  they disagree — the host and `coder_eval_adapter` (the protocol names), a record model and its
  readers (`task_json_view`, `reports/`, resume, the bridge), a CLI flag and `RunOptions`, a
  harness contract and its decoder, an environment variable that one side sets and the other
  reads.

## Lens: ripple

What else must change with the diff. Rubric items 10, 11, 17, 22, 24.

- `git grep` every renamed or deleted symbol, record key, config key, CLI flag, environment
  variable and path, across `src/`, `harnesses/`, `vendors/`, `tests/`, `docs/`,
  `tasks/`, `experiments/`, `plugins/` and `.claude/`. A hit that the diff did not update is a
  finding.
- Every `Field(description=...)`, docstring and ADR line that describes changed behaviour still
  agrees with the code.
- An ADR decision that the diff adds or grows holds no mechanism, at most one sentence of measured
  result, and no security limit (ADR 0001#adr-states-decision-holds, ADR 0001#each-kind-text-has).
- A number that two views show (a mean, a pass rate, a cost) has one function. Grep for a second
  computation.
- A new record or `Versions` field reaches `task_json_view`, the generated docs (`make generate`)
  and the Evalboard bridge (`src/coder_eval/pipeline/legacy/`), which renders only
  `coder_eval`, `cli_version` and `tool_plugins` from `environment_info`.
- Prose states the system as it is: no date, no history words ("now", "no longer", "was").

## Lens: parity

What a consumer sees. The 0.12 line is the checkout at `../coder_eval` (plans call it `OLD/`);
the skills corpus is at `$SKILLS_REPO_PATH`, else `../skills`. If a checkout is absent, say
"parity not checked" — do not guess.

- For each changed behaviour that 0.12 also has (hook order, a default, a path, a permission
  mode, a status, a shell), read the 0.12 code and state the difference.
- `git -C <skills> grep` each changed key, path, environment variable and refusal message: does
  a task file or a script there depend on the old behaviour? A plan-time refusal that refuses a
  whole corpus file is High.
- A difference that a consumer can see needs a CHANGELOG line. A difference with none is a
  finding.

## Lens: tests

Whether the tests prove the change. Rubric items 9, 12, 13, 21.

- Each changed behaviour has a test that fails without the change; name the behaviour that has
  none.
- Each condition of a new or changed check (a clause, a guard, an alternative of a pattern) has a
  test that fails when that condition alone is removed; name the condition that has none.
- An assertion that passes for the wrong reason (counts a path name as a write, matches a
  substring of a longer value, asserts on a mock it set itself).
- A timing budget that a loaded CI runner can miss; a test that leaves files in the temp
  directory; a test that needs a network or a key without its marker.
- Mocks of vendor types use `spec=` with the installed class; a decoder is tested by replaying a
  recorded stream.
- **Guard soundness.** When the diff edits a guard (`tests/lint/rules/`, `tests/lint/README.md`,
  the import-linter contracts or ruff/pyright settings in `pyproject.toml`, `Makefile`,
  `conftest.py`, `.github/workflows/`): does an alias import, a wrapper, a
  re-export or a moved file escape the rule? Does a file the rule must cover fall outside its
  glob? Does a script pass when its input is empty or its probe fails (`|| true`, no
  `set -euo pipefail`, `check=False`)? Does the guard have a test that fails when the guard is
  removed? When a guard and the code it judges change together, state for each guard edit
  whether it widens, keeps or narrows what the guard catches; a narrowing is at least High and
  needs the user's ruling.
- If a plan drives the change: every item of the phase's **Changes**, **Tests to Write** and
  **Acceptance Criteria** is implemented, and no hunk lacks an item.
