# 0020. Tests, CI, the lint ladder and the development loop

## Context

The checks of coder-eval run in four places: the agent's edit loop, the git commit, the CI jobs of a
pull request and the live jobs of a pull request and of `main`. A check that is written once per
place drifts. A vendor CLI can stop honouring a contract row while every offline test stays green.
Ruff, pyright and import-linter hold the generic defect classes; a custom `R` rule of the lint
ladder (`tests/lint/README.md`) holds a domain invariant that no tool sees.

## Decision

- <a id="make-verify-gate-every"></a>**`make verify` is the gate, and every runner calls make
  targets.** A developer, `release.yml` and the jobs of `pr-checks.yml` run the same targets, so a
  change to a check edits one target. The commit gate is a git
  `pre-commit` hook that runs `make check lint`, so it also guards a human commit.
- <a id="make-audit-stays-out"></a>**`make audit` stays out of `make verify`.** It runs pip-audit
  and bandit. CI runs it in the `static` job; a developer runs it before a dependency change.
- <a id="ci-gate-runs-parallel"></a>**CI runs the gate in parallel jobs, and `quality-gate` joins
  them.** It passes only when every job that runs a check of the gate succeeded. So the required
  check keeps its name while the jobs change;
  `tests/test_workflows.py` fails when a goal of `verify`, `audit` or `test-docker` runs in no job
  that it needs. A shard keeps a test by the CRC-32 of its node id without the parameters
  (`tests/shard.py`), so one test function's cases stay in one session, where the reach floor of
  `tests/conftest.py` counts them.
- <a id="one-list-accepted-advisories"></a>**One list of accepted advisories.** `make audit` builds
  its pip-audit ignores from the `[[IgnoredVulns]]` of `osv-scanner.toml`, which osv-scanner reads
  too. `tests/test_workflows.py` fails a workflow that ignores an advisory of its own.
- <a id="action-dogfood-agentless"></a>**`action-dogfood` runs `action.yml` from the checkout, on
  the agentless kind, with no secret.** Only a runner can run the composite action, so
  this job is the one check that is not a make target; what it checks after the action is
  `make check-action-run`. It runs for a fork and for Dependabot too.
- <a id="live-jobs-run-per-group"></a>**Live tests run in one job per group, on a same-repo pull
  request and on a push to `main` or `develop`.** A group of `live.yml` is a kind of
  `tests/live/models.py::LIVE_MODELS`, or `shared` (`tests/live/gates.py::live_group`), and each job
  gets only the secrets of its group, so a key reaches only the job that spends it. A vendor CLI
  that stops honouring a contract row fails the same-repo pull request that changes it. A Dependabot
  pull request skips them, so its bump fails on the merge.
- <a id="live-gate-joins-groups"></a>**`live-gate` is the one live check that a ruleset can
  require.** A skipped group reports under another name, so a ruleset that names a group blocks a
  fork's pull request. `live-gate` passes when every group passed or every group was skipped.
- <a id="rate-limited-live-case-reruns"></a>**A rate-limited `cli` case runs once more**, as
  does one that a Delegate backend fault ends. Such a turn measures nothing.
- <a id="live-require-fails-unmet"></a>**In CI a missing prerequisite fails a live test.** The live
  jobs set `LIVE_REQUIRE=1`, so a missing credential, model variable, docker image or fixture is a
  failure (`skip_unmet`), and a session that passes no test fails. Without it, a job with no key
  stays green and runs nothing.
- <a id="live-tests-use-haiku"></a>**Live tests use the low-cost model of their kind, never
  Opus.** A live suite is a recurring bill. `tests/live/models.py::LIVE_MODELS` maps a
  harness kind to its live model and `-D` overrides. Two exceptions: `TestTwoModels` also runs a
  Sonnet sub-agent, and `SEARCH_MODELS` gives Delegate's grader search Haiku (`LUNA` refuses
  it).
- <a id="owner-mkdtemp-removes"></a>**The owner of a `mkdtemp` removes it.** Code that makes a temp
  tree removes it on every path, or hands it to the one owner that does. An autouse fixture in the
  root `conftest.py` fails a test that leaves an entry in `tempfile.tempdir`. SIGKILL is accepted.
- <a id="0-12-7-read"></a>**0.12.7 is a read-only reference, not an oracle.** Nothing imports its
  package, and no test takes its expected value from what the 0.12.7 program does. A test whose
  input is a 0.12.7 record checks this repository's reader.
- <a id="tests-lint-readme-md"></a>**`tests/lint/README.md` is the only list of the rules.** An ADR
  cites a rule by its id, because a second copy of the list drifts.
- <a id="tool-holds-rule-can"></a>**A tool holds a rule when it can; a custom rule holds what no
  tool sees.** A defect class that a ruff group, pyright or an import-linter contract finds gets no
  `R` rule.
- <a id="anchor-means-whole-string"></a>**A `$` anchor means the whole string, and R18 holds it.**
  `$` also matches before a final newline, and no ruff rule finds that.
- <a id="every-file-write-named-site"></a>**Every direct file write outside the store is a named
  site.** A write into a tree that another party authored can follow a link placed there. No static
  predicate tells such a tree from a directory the run just made, so
  `tests/test_tree_hygiene.py::WRITE_SITES` lists each site, and a new site is a review decision: it
  refuses a link first (`env/steps.py::_unlinked`) or writes into a directory it made.
- <a id="rule-once-stays-unless"></a>**A rule once on stays on, unless an ADR deletes it under one
  of three conditions.** The rule catches nothing; a selected ruff rule or an import-linter contract
  subsumes it; or it judges prose and not code. The deleting change removes the rule's module, its
  tests, its runner entry and its id in `[tool.ruff.lint].external`.
- <a id="documents-name-pyright-scope"></a>**The documents name the pyright scope, and review holds
  them.** pyright checks `tests/live` and `tools/`; the rest of `tests/` stays out. No test checks
  the documents: such a sensor would have to model pyright's semantics. `make typecheck` runs
  pyright for Linux and for Windows, so its result does not depend on the host.
- <a id="one-contract-holds-eight"></a>**One contract holds every plugin package, and ruff holds the
  tests of each harness.** `tests/test_tree_hygiene.py::test_the_plugin_lists_agree` ties the
  contract's list to the tree, and ruff `TID251` holds `harnesses/*/tests/`. A third-party author
  copies those tests, so they import `coder_eval.spi` and `coder_eval.testing` only.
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
- **A rerun of each failed live test.** It hides an intermittent defect.
- **One matrix job for all the groups.** A test cannot read its per-entry secret expressions as one
  map per job.
- **A custom AST rule for a class that a tool holds.** Two rules for one defect give two ids and two
  `noqa` codes for one line.
- **Ruff `TID251` and `S103` in place of R05 and R15.** They miss `(a - b).total_seconds()`,
  `Path.chmod` and `mode | 0o044`.
- **"Once on, always on" with no exception.** A rule that catches nothing keeps a module, its tests
  and a `noqa` for no protection.
- **A rule that every write opens `O_NOFOLLOW`.** Most writes go into a directory the run just made,
  and Windows has no `O_NOFOLLOW`.
- **pytest-split or another shard plugin.** It is a new dependency, and its durations file goes
  stale.
- **An environment variable that selects the shard.** A child pytest of a test gets it and counts
  only one shard.
- **A cached framework image.** It saves less than a minute of a docker shard and is older than its
  sources.
- **A composite action for the setup steps.** The pin check reads only the workflow files.
- **One required check per shard.** A change of the shard count would change the required checks.

## Consequences

- A change to a check edits its make target, and CI follows; a new extra that the gate needs goes
  into `SYNC_EXTRAS`.
- A new goal of `verify` needs a job of `pr-checks.yml` that `quality-gate` needs, and a new kind in
  `LIVE_MODELS` needs a caller job in `live.yml`; `tests/test_workflows.py` fails until each has
  one.
- A new rule needs its ladder row and a decision; `tests/test_lint_ladder.py` fails until the ladder
  rows, the `external` ids and the rule modules name one set of ids.
