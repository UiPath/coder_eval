# 0029. The conformance kit

## Context

`coder_eval.testing` is the test surface that a harness or a criterion package uses
(arch#testing-kit). A package outside the core relies on it, so that surface is a promise. A vendor
CLI can stop honouring a contract row while every offline test stays green, so the kit also holds a
live bench.

## Decision

- <a id="kit-exports-pinned-lists"></a>**The kit exports pinned lists.** `tests/test_spi.py` pins
  `coder_eval.testing.__all__` and the names of `conformance`, `bench`, `goldens` and `scrub`. A new
  name fails the test until its list changes, which is where the decision is made.
- <a id="kit-does-not-import"></a>**The kit does not import pytest and reaches no higher than it
  must.** Every check raises `AssertionError`. `coder_eval.testing`, `testing.contract` and
  `testing.goldens` reach only `kernel` and `schema`, so a plugin's offline suite pulls in no runner
  and no environment.
- <a id="kit-fakes-are-native-programs"></a>**A fake program that the kit writes runs by its name
  and by its path on every host.** On Windows it is an `.exe` launcher, so `CreateProcess`,
  `shutil.which` and an SDK's `Popen` each start it, and no batch file sees its arguments
  (`testing/conformance.py::write_program`).
- <a id="assert-contract-cases-holds"></a>**`assert_contract_cases` holds the live-verdict
  promises.** A live criterion promises to be deterministic and monotonic (after `pass` or `fail`,
  never `undecided` again), which no type can hold. R08 makes the cases mandatory.
- <a id="decoder-output-data-one"></a>**Decoder output is data, and one rule regenerates it.**
  Decode cases and stream goldens are stored files. `UPDATE_SNAPSHOTS=1` is the one regeneration
  rule, and a regenerated golden or case is reviewed as code.
- <a id="kind-parity-matrix"></a>**One matrix holds the rules every harness kind shares.**
  `tests/contract/harness/test_kind_parity.py` runs each row over every registered kind that runs an
  agent. A kind that cannot meet a row is a strict xfail in one table, with its reason, so a fix
  turns the cell red until the table loses the row.
- <a id="bench-has-four-verdicts"></a>**The bench has four verdicts, and only `DRIFT` fails.**
  `SKIPPED` is no evidence and never flips a row; `DRIFT` is positive evidence that an enforced row
  did not hold. The judged outcomes are an allowlist (`JUDGED_OUTCOMES`), and the marker name
  carries a nonce per run, so a stale file cannot pass.

## Alternatives rejected

- **A batch-file fake on Windows.** `cmd.exe` parses its arguments again (ADR
  0027#windows-program-found-on), so the fake does not get what the harness sent.
- **Contract and golden checks that import the runner.** A plugin's offline suite would pull in an
  environment and a runner that it does not use.
- **A type for the live-verdict promises.** No type can hold that a verdict is deterministic and
  monotonic.
- **A bench that fails on `SKIPPED`.** A probe that gave no evidence does not show that the row
  stopped holding.
- **A fixed marker name in the bench.** A stale file of an earlier run could pass a probe.

## Consequences

- A contract row that stops holding on a new vendor CLI fails the bench case in the live job of that
  kind (ADR 0020#live-jobs-run-per-group).
