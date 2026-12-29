# Architecture decision records

One file per topic, `NNNN-<slug>.md`. [0001](0001-decision-records-and-docs.md) holds the policy for
the ADRs, `docs/design/architecture.md` and the backlog. To write an ADR, copy any ADR; `make
generate` writes the index below and names a section that is missing or out of place, and a decision
or an ADR over its size limit. A review finding that no check guards yet goes in
[docs/design/backlog.md](../design/backlog.md). A decision is a bullet
`- <a id="slug"></a>**Name.**`, and a citation names its anchor: `ADR NNNN#slug`.

## Index

<!-- adr-index:start -->
| ADR | Title |
|---|---|
| [0001](0001-decision-records-and-docs.md) | The decision records and the docs |
| [0002](0002-repository-packages-and-release.md) | The repository, its packages, the install and the release |
| [0003](0003-the-plugin-spi.md) | The plugin SPI, the registries and the harness base classes |
| [0004](0004-records-and-the-run-store.md) | The records, `stream.jsonl` and the run store |
| [0005](0005-facts-the-reducer-and-the-monitor.md) | Facts, the reducer and the monitor |
| [0006](0006-outcomes-errors-and-retry.md) | Outcomes, error kinds and retry |
| [0007](0007-the-turn-process-lifecycle.md) | The turn's process lifecycle: deadline, stop, kill and interrupt |
| [0008](0008-usage-cost-and-budgets.md) | Usage, pricing, cost and budgets |
| [0009](0009-credentials-and-redaction.md) | Credentials, secrets and redaction |
| [0010](0010-the-environments.md) | The environments: local, tempdir and docker |
| [0011](0011-material-home-and-the-workspace.md) | Material, HOME and the workspace lifecycle |
| [0012](0012-the-grade-environment.md) | The grade environment and its integrity record |
| [0013](0013-criteria-and-judges.md) | Criteria |
| [0014](0014-what-plan-refuses.md) | What `plan` refuses and what it warns about |
| [0015](0015-tallies-suites-and-experiments.md) | Tallies, suites, experiments, the prompt and the config overlay |
| [0016](0016-reports-export-and-migrate.md) | Reports, telemetry and exit codes |
| [0017](0017-the-claude-code-harness.md) | The Claude Code harness |
| [0018](0018-the-other-harnesses.md) | The Codex, OpenCode, Pi and Antigravity harnesses |
| [0020](0020-tests-ci-and-the-dev-loop.md) | Tests, CI, the lint ladder and the development loop |
| [0021](0021-the-session-adapter.md) | The session adapter |
| [0023](0023-the-delegate-harness.md) | The Delegate harness |
| [0024](0024-the-grok-build-harness.md) | The Grok Build harness |
| [0025](0025-the-freehand-harness.md) | The Freehand harness |
| [0026](0026-followed-files.md) | Followed files |
| [0027](0027-the-windows-host.md) | The Windows host |
| [0028](0028-the-docker-images-and-mounts.md) | The docker images and the framework mounts |
| [0029](0029-the-conformance-kit.md) | The conformance kit |
| [0030](0030-the-0-12-7-bridge-and-migrate.md) | The 0.12.7 bridge and `migrate` |
| [0031](0031-the-judges.md) | The judges |
| [0032](0032-criterion-packages.md) | Criterion packages |
<!-- adr-index:end -->
