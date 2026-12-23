# 0026. Followed files

## Context

Some CLIs write structured records to a file while the turn runs, and their stdout holds only a
summary. Freehand is one: its stdout gives no token count before `result`, and its session journal
gives the usage of each model call. A decoder of stdout cannot see these records. A replay must
decode them from the stored stream as the live run did (ADR 0004#replay-rederive-read-stream).

## Decision

- <a id="followed-file-names-stream-path"></a>**A launch names its followed files in
  `CliLaunch.follow`.** Each entry is a `FollowedFile(stream, path)`, a file of JSON lines. A
  component of `path` with a glob character starts a pattern, because a CLI can name its session
  folder itself, and the runner follows every match, each from its own offset.
  `harness/launch.py::FollowedFile` holds the path rules.
- <a id="followed-file-polled-read"></a>**The runner reads each followed file again every
  `POLL_SECONDS`, and one last time after the reap.** It reads with `Environment.read` and
  `Environment.walk`, so one code path serves every driver. The last read stores a torn last line
  too, before `finish`. The offsets live for the whole replicate, so a later attempt or turn does
  not store a line again. In the live Freehand cases a record reached its stored line in at most 496
  ms on the local driver and 616 ms under docker.
- <a id="followed-line-src-follow"></a>**A followed record is a `follow` line, and it takes the path
  of a stdout line.** The line is a `HarnessLine` with `src: "follow"` and the `stream` name (ADR
  0004#src-set-closed). `TurnAttempt.line` stores, redacts and decodes it as it does a stdout line,
  so it counts toward every token and cost budget, and it is stall activity: only a live writer
  appends to the file. `JsonLineDecoder.decode_followed` gives its facts.
- <a id="followed-file-rewrite-refused"></a>**A rewritten file is not read again from its start.**
  When a file shrinks, is gone, or the bytes already read change, the runner writes one
  `followed_file_rewritten` event and goes on with what is appended later
  (`schema/records/stream.py::FollowedFileRewritten`). It does not stop reading the path, because
  the facts that a decoder keeps for a later record would then wait until `finish`, out of reach of
  the caps.
- <a id="silent-followed-file-event"></a>**A followed file that stored no line in an attempt that
  opened a generation gives one runner event.** After the final read, `Follower` writes one
  `followed_file_silent` event and one WARNING for each such stream. The causes are a read that
  keeps failing, a pattern that matches nothing, and a CLI release that writes its records to
  another file. A decoder that waits for followed records then gives the caps and the stall watchdog
  nothing until `finish`, so only the turn deadline stops a stalled turn; the event makes that
  visible. An attempt whose child the runner killed, or reaped after a cancel from outside, gets no
  event, because its file can still be behind its stdout.
- <a id="followed-file-order-not-kept"></a>**The stored stream does not keep the order of the writes
  across stdout and a followed file.** A stdout line can come before the followed record that the
  CLI wrote first, with each measured mechanism. So a decoder joins the two sources by its own keys,
  such as a turn number, and not by the order of the lines. Under `TURN_CLOCK` a fact that a decoder
  holds until a followed record arrives takes the stamp of the line that releases it.
- <a id="followed-file-reads-as-reader"></a>**The runner reads a followed file as the reader of the
  environment, and it follows links.** Under docker that is the root grader layer
  (`env/docker_files.py::read`), so a tool that the agent puts on its PATH cannot answer the read;
  on the local driver it is the host user. A path that is not a regular file (a FIFO, a socket or a
  device, also behind a link) reads as missing, so it cannot block a read. A followed file is as
  trusted as the stdout of the CLI, because the agent's own tools can append records to it.
  `SECURITY.md` (Known residual risks) lists what a forged record and a planted link can do.

## Alternatives rejected

- **`exec_stream` with `tail -F`.** `tail` is not on Windows, and under docker it runs from the
  image PATH, which the agent can write. It lags more than the poll (measured), and it needs its own
  process lifecycle beside the child's (ADR 0007#one-kill-per-attempt, ADR
  0007#cleanup-runs-end-under).
- **A read from the start again after a rewrite, as `RecorderLog` does.** That is correct for
  evidence, but an append-only journal read again books every generation two times.
- **A fixed path from the session id of a stdout line.** The follower then needs a decoded value,
  and a replay cannot show which file the runner read.

## Consequences

- A line with no `stream` key parses with `stream` `None`.
