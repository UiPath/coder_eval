# 0004. The records, `stream.jsonl` and the run store

## Context

A replicate produces raw harness output, runner decisions, a trajectory, an execution record and
grades. Each fact must have one source, so that a newer decoder or a fixed fold can re-derive every
view from what is stored. On a CLI harness the runner owns the pipes; on an SDK harness the vendor
SDK owns the process and the wire. A dataset run can hold thousands of rows.

## Decision

- <a id="replicate-writes-four-records"></a>**A replicate writes four records, and the stream is
  their source.** `stream.jsonl` holds every raw line and every runner event, host-stamped, in order
  and unfiltered; `trajectory.json` and `execution.json` are views folded from it, and no option
  turns the stream off. A `Fact` decoder never sees a runner line, and `fold_execution` reads no
  harness line, so a replay rebuilds the kills, stalls and retries.
- <a id="trajectory-is-atif"></a>**The trajectory is ATIF v1 with one typed extension.** The minor
  version is `ATIF_SCHEMA_VERSION`, the newest that the pinned Harbor range reads. ATIF fields keep
  their ATIF meaning. What ATIF lacks is a typed model under `extra.coder_eval` at every
  level; there is no second trajectory model.
- <a id="every-json-record-carries"></a>**Every JSON record carries `schema_version`, and the models
  generate the schemas.** `make generate` writes the JSON Schemas and the record-format docs from
  the models in `schema/records/`. A reader refuses a version it does not know. An optional field
  with a `None` default is added under the same `schema_version`; a removed, renamed or retyped
  field bumps it once that version is released; before its first release a field is removed or
  renamed under the same version. A field whose type is widened, so that every stored record still
  validates, keeps the version; an old reader then refuses a newer record that uses the wider type
  with a validation error, not a version refusal. A new reader reads every old record; an old reader
  that refuses a newer record is the accepted cost.
- <a id="src-set-closed"></a>**A stream line is closed: its `src` set and its runner events.**
  `parse_stream_line` refuses an unknown `src`, an unknown `event` and an unknown key. A new runner
  event is a new model in `RunnerLine`.
- <a id="stream-redacted-write-kept"></a>**The stream is redacted at write and kept with the run.**
  `RunStore` writes each line through the run's redactor, the same one that the reports use.
- <a id="replay-rederive-read-stream"></a>**Replay and rederive read the stream.** `replay` reads
  the `stream_opened` header first and refuses a stream that does not start with it. `aggregate
  --rederive` replays each stream through its harness's decoder, folds the runner lines again and
  writes both views through the store.
- <a id="cli-line-stream-stores"></a>**A `cli_line` stream stores both directions of the CLI's
  stdio.** `stdin` is every line the host wrote, on Claude Code the control-protocol replies too.
  `CliTransport` tees stdin and stdout before the SDK parses or writes anything, so Claude Code's
  decoder never reads the SDK's typed messages and a Claude stream replays with no SDK.
- <a id="sdk-message-stream-stores"></a>**An `sdk_message` stream stores each SDK notification and
  replays only with the pinned SDK.** On Codex and Antigravity the runner never sees the bytes.
  `replay` refuses the stream when the SDK is missing or at another version than the header names.
- <a id="rows-jsonl-gets-one"></a>**`rows.jsonl` gets one line per record write, and nothing
  rewrites the index per row.** `RunStore.append_row` builds the row from that key's own records, so
  a row costs the same at row 5,000 as at row 1. `run.json` is written only when a command reindexes
  or publishes, and nothing reads it back to compute a value.
- <a id="aggregate-rebuilds-every-row"></a>**`aggregate` rebuilds every row from the records.** It
  appends a key's rebuilt row when the line it would write (rounded and redacted) differs from the
  key's last line, so a repaired record reaches `run.json` with no flag. `--rederive` adds only the
  stream replay. A quarantine that names a record the rebuild reads is dropped; any other stored
  quarantine is kept. Every reindex also rebuilds a key whose last line disagrees with what a stat
  and the `grades.jsonl` read show (`has_grade` against the grade file; a not-started row beside an
  `execution.json`), and appends it under the same comparison. `aggregate` must not run while
  another process writes the run directory: the store's lock holds one process only.
- <a id="windows-write-retries-sharing"></a>**On Windows an atomic write or append retries a sharing
  violation.** Three operations in the run directory are tried again when they fail with
  `PermissionError`: the open of a file for an append, the open of a replicate log, and the
  `os.replace` that publishes an atomic write. Each is tried at most 50 times with 10 ms between two
  tries, because a scanner can hold a new file open for a short time. Then the last error raises.
  No other operation of the store is tried again. On POSIX that error raises at once.
- <a id="record-does-not-parse"></a>**A record that does not parse quarantines its row, not the run,
  and no reader repairs a record.** `RunStore` records the parse failure as the row's `quarantine`,
  `rederive` skips the key, and the run still lists and reports from `rows.jsonl`.
- <a id="ids-are-portable-names"></a>**A variant id, and each `/`-separated segment of a task id, is a
  name that every host can hold as a directory.** `write_plan` refuses an id that holds `\ : < > " |
  ? *` or a control character, ends in `.` or a space, or is a Windows device name (`CON`, `PRN`,
  `AUX`, `NUL`, `COM1`–`COM9`, `LPT1`–`LPT9`, with or without an extension, in any case). The
  refusal applies on every host, so no host writes a run whose ids another host refuses for these
  names. It does not refuse two ids that differ only in letter case, or a device name outside this
  list. `migrate` refuses a 0.12.7 run with such a directory name before it writes anything; the
  user renames the directory and migrates again.

## Alternatives rejected

- **An opt-in raw stream.** A run without the stream cannot be replayed or re-derived.
- **A Claude decoder that reads the SDK's typed messages.** Its replay would need the SDK's parser.
- **Rewriting `run.json` after every write.** A run of thousands of rows makes that quadratic.
- **A reader that repairs a broken identity.** Each reader would repair it differently.
- **A `schema_version` bump for every additive field.** Every stored run becomes unreadable unless
  each reader accepts both versions.
- **Rows rebuilt only under `aggregate --rederive`.** A plain `aggregate` then publishes a stale row
  after a record is repaired by hand or by another command.

## Consequences

- A new runner event is a member of `RunnerLine`, and the same change runs `make generate`.
- A decoder fix or a fold fix reaches a stored run through `aggregate --rederive`, with no new run.
- Only `RunStore` knows a record's file name and writes it (R02).
