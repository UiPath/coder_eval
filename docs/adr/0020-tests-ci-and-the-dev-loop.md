# 0020. Tests, CI, the lint ladder and the development loop

## Context

The checks of coder-eval run in four places: the agent's edit loop, the git commit, the CI jobs of a
pull request and the live jobs of a pull request and of `main`. A check that is written once per
place drifts. A vendor CLI can stop honouring a contract row while every offline test stays green.
A harness package outside the core needs a test surface that it can rely on, so that surface is a
promise. Ruff, pyright and import-linter hold the generic defect classes; a custom `R` rule of the
lint ladder (`tests/lint/README.md`) holds a domain invariant that no tool sees.

## Decision

- <a id="make-verify-gate-every"></a>**`make verify` is the gate, and every runner calls make
  targets.** CI runs `make verify`, and each check of `pr-checks.yml` is a make target. So a change
  to a check edits one target, and a developer runs what CI runs. The commit gate is a git
  `pre-commit` hook that runs `make check lint`, so it also guards a human commit.
- <a id="make-audit-stays-out"></a>**`make audit` stays out of `make verify`.** It runs pip-audit
  over the locked set and bandit over the shipped code. CI runs it in `quality-gate`; a developer
  runs it before a dependency change.
- <a id="one-list-accepted-advisories"></a>**One list of accepted advisories.** `make audit` builds
  its pip-audit ignores from the `[[IgnoredVulns]]` of `osv-scanner.toml`, which osv-scanner reads
  too. `tests/test_workflows.py` fails a workflow that ignores an advisory of its own.
- <a id="action-dogfood-agentless"></a>**`action-dogfood` runs `action.yml` from the checkout, on the
  agentless kind, with no secret.** Users run the composite action, and only a runner can run it,
  so this job is the one check that is not a make target; what it checks after the action is
  `make check-action-run`. The `none` kind and a `tempdir` task make no model call, so the job
  runs for a fork and for Dependabot too, and it costs nothing.
- <a id="live-jobs-run-per-group"></a>**Live tests run in one job per group, on a same-repo pull
  request and on a push to `main` or `develop`.** A group is a harness kind of
  `tests/live/models.py::LIVE_MODELS`, or `shared` for a live test of no one kind
  (`tests/live/gates.py::live_group`). `live.yml` calls `live-suite.yml` once per group and passes
  only the secrets of that group, so a key reaches only the job that spends it. A fork's or
  Dependabot's pull request skips the jobs, because they read secrets. So a vendor CLI that stops
  honouring a contract row fails the same-repo pull request that changes it; a Dependabot bump of
  a vendor package fails on the push that merges it. The Harbor round trips are the group
  `harbor`, which `harbor-e2e.yml` runs. A local run measured these group times, rounded up to
  whole minutes: claude-code 15, shared 19, antigravity 11, pi 7 and codex 6. The opencode group
  takes 15 in CI, where a plan-mode turn can run to its 300-second turn timeout. A
  caller's `timeout_minutes` is two times the group's time plus 10 minutes of CI setup. It is a
  multiple of 5 and at least 30. The delegate job has no measured time, so it keeps 60.
- <a id="live-require-fails-unmet"></a>**In CI a missing prerequisite fails a live test.** The live
  jobs set `LIVE_REQUIRE=1`. Then a missing credential, model variable, docker image (or one of
  the wrong architecture for the kind) or fixture is a failure (`skip_unmet`), and a session that
  passes no test fails. A skip by design, such as a docker-only case on the local driver, stays a
  skip. Without it, a job whose key was rotated stays green and runs nothing.
- <a id="live-tests-use-haiku"></a>**Live tests use Haiku or the cheapest vendor model, never
  Opus.** A live suite is a recurring bill. `tests/live/models.py::LIVE_MODELS` is the one map from
  a harness kind to its live model. `TestTwoModels` also runs a Sonnet sub-agent, the cheapest way
  to get a second model. The Codex v2 sub-agent case runs `tests/live/models.py::CODEX_V2_SPAWNER`,
  because the model selects the spawn shape (ADR 0018#codex-v2-spawn-started-item).
- <a id="owner-mkdtemp-removes"></a>**The owner of a `mkdtemp` removes it.** Code that makes a temp
  tree removes it on every path, or hands it to the one owner that does. An autouse fixture in the
  root `conftest.py` fails a test that leaves an entry in `tempfile.tempdir`. `try/finally` covers
  an exception and Ctrl-C; SIGKILL is accepted.
- <a id="shipped-modules-import-everywhere"></a>**Every shipped module imports on Windows.** No
  module reads `signal.SIGKILL`, `os.killpg`, `os.getuid` or another POSIX-only name at import; a
  read goes inside a function, behind a branch on `env.host.POSIX` or a check that the name
  exists. `tests/test_shipped_imports.py` imports every module of the shipped packages, and the
  `windows` job runs it. The reads at call time are checked on the `windows` job's suite and in
  the one Claude turn of `windows-smoke`.
- <a id="windows-job-runs-passing"></a>**The `windows` job runs `make test-windows`: the `make
  test` suite, `coder-eval --help` and the agentless smoke.** A Windows failure is fixed, or the
  test skips with a reason that names the POSIX capability it needs. The job runs on
  `uipath-windows-latest` (`windows-latest` for a fork). The target lists `test` as its
  prerequisite, so Windows runs the suite that `make test` runs on Linux and macOS, and the smoke is
  `tasks/agentless_smoke_test.yaml`. Measured: the suite takes about 8 minutes on
  `uipath-windows-latest` and about 16 minutes on `windows-latest`; the job's `timeout-minutes` is
  two times the slower runner's time, and at least 30.
- <a id="windows-smoke-runs-hello"></a>**`windows-smoke` runs `hello_date` with Claude through
  Bedrock on Windows, and never for a fork.** It is a separate job, because a job that reads a
  secret carries the fork guard in its own `if` (`tests/test_workflows.py`), and the `windows` job
  must still run for a fork. The CLI is the SDK wheel's `claude.exe`, so `uv.lock` pins it. It can
  be different from the Docker image's `CLAUDE_CODE_VERSION`, and each run records the version
  that ran (`stream_opened`). Nothing forces the two pins to be equal, so an SDK update needs a
  Docker pin update too.
- <a id="0-12-7-read"></a>**0.12.7 is a read-only reference, not an oracle.** Nothing imports its
  package, and no test takes its expected value from what the 0.12.7 program does. A test whose
  input is a 0.12.7 record checks this repository's reader.
- <a id="kit-exports-pinned-lists"></a>**The kit exports pinned lists.** `tests/test_spi.py` pins
  `coder_eval.testing.__all__` and the names of `conformance`, `bench`, `goldens` and `scrub`. A new name
  fails the test until its list changes, which is where the decision is made.
- <a id="kit-does-not-import"></a>**The kit does not import pytest and reaches no higher than it
  must.** Every check raises `AssertionError`. `coder_eval.testing`, `testing.contract` and
  `testing.goldens` reach only `kernel` and `schema`, so a plugin's offline suite pulls in no runner
  and no environment.
- <a id="kit-fakes-are-native-programs"></a>**A fake program that the kit writes runs by its name
  and by its path on every host.** On POSIX it is a script with a shebang. On Windows it is
  `<name>.exe`, distlib's console launcher with a shebang and a zip whose `__main__.py` runs
  `<name>-script.py`. `CreateProcess`, `shutil.which` and an SDK's `Popen` each start it, and no
  batch file sees its arguments. distlib is a `dev` dependency; the kit imports it only on Windows.
- <a id="replay-refuses-what-cannot"></a>**`replay` refuses what it cannot decode faithfully and
  ends what the stream left open.** It refuses a stream of another harness kind or another SDK
  version. A turn left open ends `CRASHED`: a torn stream is not a completed turn.
- <a id="assert-contract-cases-holds"></a>**`assert_contract_cases` holds the live-verdict
  promises.** A live criterion promises to be deterministic and monotonic (after `pass` or `fail`,
  never `undecided` again), which no type can hold. R08 makes the cases mandatory.
- <a id="decoder-output-data-one"></a>**Decoder output is data, and one rule regenerates it.**
  Decode cases and stream goldens are stored files. `UPDATE_SNAPSHOTS=1` is the one regeneration
  rule, and a regenerated golden or case is reviewed as code.
- <a id="kind-parity-matrix"></a>**One matrix holds the rules every harness kind shares.**
  `tests/contract/harness/test_kind_parity.py` runs each row over every registered kind that runs an
  agent: a main-thread step names its model, a recording has a measured cost, a decode case ends a
  failed call `error`, and a decode case ends a refused call `permission_denied`. A kind that cannot
  meet a row is a strict xfail in one table, with its reason, so a fix turns the cell red until the
  table loses the row.
- <a id="bench-has-four-verdicts"></a>**The bench has four verdicts, and only `DRIFT` fails.**
  `SKIPPED` is no evidence and never flips a row; `DRIFT` is positive evidence that an enforced row
  did not hold. The judged outcomes are an allowlist (`JUDGED_OUTCOMES`), and the marker name
  carries a nonce per run, so a stale file cannot pass.
- <a id="tests-lint-readme-md"></a>**`tests/lint/README.md` is the only list of the rules.** An ADR
  cites a rule by its id and does not restate its row, because a second copy of the list drifts from
  the tests that hold it.
- <a id="tool-holds-rule-can"></a>**A tool holds a rule when it can; a custom rule holds what no
  tool sees.** A defect class that a ruff group, pyright or an import-linter contract finds gets no
  `R` rule.
- <a id="anchor-means-whole-string"></a>**A `$` anchor means the whole string, and R18 holds it.** `$`
  also matches before a final newline, so a check of an identifier, a key or a variable name
  accepts a value that ends in `\n`. A suffix search has the same defect, so R18 judges `search`
  too. No ruff rule finds it.
- <a id="test-spawn-fresh-environment"></a>**A test spawn's fresh environment keeps `SYSTEMROOT`, and
  R19 holds it.** A Windows child without `SYSTEMROOT` does not start, and the defect shows only on
  the Windows job. R19 has its own roots, so the other rules do not judge the root `tests/` tree.
- <a id="every-file-write-named-site"></a>**Every direct file write outside the store is a named
  site.** A write into a tree that another party authored (a template's staging tree, the
  workspace, the agent's HOME, a run directory) can follow a link placed there. No static predicate
  tells such a tree from a directory the run just made, so
  `tests/test_tree_hygiene.py::WRITE_SITES` lists each call that R02's write predicate, a
  `FileHandler` or an `extractall` names, and a new site is a review decision: it refuses a link
  first (`env/steps.py::_unlinked`, the store's `O_NOFOLLOW` opens) or writes into a directory it
  made. A rule that every write opens `O_NOFOLLOW` is rejected: most writes go into a directory
  the run just made, and Windows has no `O_NOFOLLOW`.
- <a id="rule-once-stays-unless"></a>**A rule once on stays on, unless an ADR deletes it under one
  of three conditions.** The rule catches nothing; a selected ruff rule or an import-linter contract
  subsumes it; or it judges prose and not code. The deleting change removes the rule's module, its
  tests, its runner entry and its id in `[tool.ruff.lint].external`.
- <a id="documents-name-pyright-scope"></a>**The documents name the pyright scope, and review holds
  them.** pyright checks `tests/live` and `tools/`; the rest of `tests/` stays out. No test checks
  the documents: such a sensor would have to model pyright's semantics. `make typecheck` runs
  pyright two times, for Linux (`pythonPlatform`) and for Windows (`--pythonplatform Windows`), so
  its result does not depend on the host, and a POSIX-only name such as `signal.SIGKILL` or
  `os.killpg` fails the Windows pass on a path that no test runs. pyright sees a `sys.platform`
  check as a guard, but not `hasattr` or the `POSIX` constant. A test stubs `POSIX` to run the
  other arm, so a name that `POSIX` guards keeps the constant and carries
  `# pyright: ignore[reportAttributeAccessIssue]` with its reason.
- <a id="one-contract-holds-eight"></a>**One contract holds every plugin package, and ruff holds the
  tests of each harness.** import-linter refuses a `coder_eval_*` wildcard, so
  `tests/test_tree_hygiene.py::test_the_plugin_lists_agree` ties the list to the tree. A harness's
  tests are no package, so ruff `TID251` holds them: its banned list is the contract's core layers,
  active only under `harnesses/*/tests/`, and `tests/test_tree_hygiene.py` ties the two lists. A
  third-party author copies those tests, so they import `coder_eval.spi` and `coder_eval.testing`
  only. The tests of `vendors/` and `internal/` test the core's integration and are not held.
- <a id="size-budget-module-limit"></a>**The size budget is a module limit and a class limit over
  the shipped packages.** A package total keeps no file readable, so no package has one. Ruff holds
  the function limits over every function that ruff reads, the test trees included.
- <a id="vendor-sdk-imported-only"></a>**A vendor SDK is imported only in its plugin's
  `adapter.py`.** import-linter drops an ignored `adapter -> SDK` edge from its graph, so it passes
  a host module that imports an `adapter` module;
  `tests/test_tree_hygiene.py::test_no_host_module_imports_an_adapter` refuses that import.

## Alternatives rejected

- **CI steps that run their own commands.** No developer runs them, so a target and its CI copy must
  agree by hand.
- **`make audit` in `make verify`.** The gate would need the network and would fail on a new
  advisory with no code change.
- **A Claude Code PreToolUse hook on `git commit`.** It runs before the permission prompt, so an
  edit of the `Makefile` becomes code that runs without consent.
- **The 0.12.7 program as the oracle of a test.** The test pins the old behaviour, not the contract.
- **A nightly live job.** It finds a drift after the change that caused it.
- **A JUnit check that at least one test passed.** All the other tests of the job can still skip.
- **One matrix job for all the groups.** It selects each secret with an expression per matrix
  entry, which a test cannot read as one map per job.
- **A custom AST rule for a class that a tool holds.** Two rules for one defect give two ids and two
  `noqa` codes for one line.
- **"Once on, always on" with no exception.** A rule that catches nothing keeps a module, its tests
  and a `noqa` for no protection.
- **Ruff `TID251` and `S103` in place of R05 and R15.** They miss `(a - b).total_seconds()`,
  `Path.chmod` and `mode | 0o044`.
- **A package line total.** A raise of the total removes no code and keeps no file readable.
- **A custom `R` rule for the harness-test imports.** ruff `TID251` finds the defect, so it gets no
  `R` rule (0020#tool-holds-rule-can).

## Consequences

- A change to a check edits its make target, and CI follows; a new extra that the gate needs goes
  into `SYNC_EXTRAS`.
- A contract row that stops holding on a new vendor CLI fails the bench case in the live job of
  that kind.
- A new kind in `LIVE_MODELS` needs a caller job in `live.yml`; `tests/test_workflows.py` fails
  until it has one.
- A new rule needs its ladder row and a decision; a deleted rule takes its module, tests, runner
  entry and `external` id with it; `tests/test_lint_ladder.py` fails until the ladder rows, the
  `external` ids and the rule modules name one set of ids.
- A harness test that imports a core module is refused by `make check`; a vendor or internal test is not.
