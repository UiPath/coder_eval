# Harness stream fixtures

One `stream.jsonl` per golden scenario: the CLI's own recorded bytes as `src: stdout` lines,
bracketed by the runner events a real run writes. `coder_eval.testing.replay` re-derives a
trajectory from these, and each harness package's decoder is tested against them.

## Provenance

A converted scenario is a golden-stream scenario of coder-eval 0.12 serialised into stream
lines. A recorded live turn is the CLI's own bytes. A hand-built stream is the CLI's own lines
from a live run, put in a runner envelope by hand, with the edits that its paragraph below names.
Each stream is a plain golden: its
`<stream>.expected.json` (below) is derived from the stream.

## The `t` rule

`t` is when the runner ingested the line, and it must share a wall clock with any stamp the CLI
embeds — the four timing buckets only tile a turn when the bracket and the embedded stamps
describe the same instants.

- **pi** carries no stamp of its own, so the conversion spaces its lines 100 ms apart from a fixed
  base.
- **opencode** stamps its own envelope, so the conversion reads that stamp and adds 1 ms of ingest
  lag. Epoch milliseconds convert **through UTC**, and so does every stamp the runner writes
  (`kernel/timing.py::utc_now`): a local conversion on either side would put the bracket and
  the embedded stamps on two clocks whenever the machine is not on UTC, and the four timing
  buckets would stop tiling the turn. The OpenCode live suite is what measured that, and
  arch#values-records records it.
- **claude-code** runs the CLI under the Claude Agent SDK and embeds no stamp the kernel
  reads, so its lines are spaced like pi's.
- **codex** stamps each item notification with its own `started_at_ms` / `completed_at_ms`, so
  the conversion reads that stamp and adds 1 ms of ingest lag, exactly as opencode's arm does; a
  notification that carries none is read a millisecond after whatever came before, which keeps
  `t` rising. The base is the fixtures' own `_T0_MS`, so a scenario with no stamp at all still
  lands in the same era as one that has them.
- **antigravity** runs under `TURN_CLOCK` and embeds no stamp the kernel reads, so its lines are
  spaced like pi's. Each stream is the lines `AntigravityHarness.drive` stores: the
  `coder_eval/session` line, the baseline `coder_eval/usage` reading, one `step` line per
  scenario step (the SDK's own `LocalConnectionStep.model_dump(mode="json")` shape, the step `id`
  the SDK's `trajectory:index` scheme), after a step that billed the conversation's cumulative
  usage as a `coder_eval/usage` reading, and the `coder_eval/idle` line that ends the turn. A
  reading takes the stamp of the line before it, since `drive` stores it right after (arch#antigravity).
- **grok-build** runs under `TURN_CLOCK` and grok stamps no line, so its lines are spaced like
  pi's.
- **freehand** runs under `TURN_CLOCK` and Freehand stamps no line, so its lines are spaced like
  pi's. Each `follow` line of the journal goes just before the stdout line that it measures or
  ends; two or more lines in one gap are spaced evenly in it.
- The runner's own lines open 100 ms before the first harness line and close 100 ms after the
  last.

## What is here, and what is not

`pi/` and `opencode/` hold six converted scenarios each plus one recorded live turn. The six
convert losslessly: their lines are the CLI's own bytes, and `coder_eval_pi.decode.PiDecoder` and
`coder_eval_opencode.decode.OpenCodeDecoder`, the decoders the registered harnesses use, replay
them (arch#opencode-and-pi). `none/` is a harness that answers
nothing, so its stream has runner lines and no harness line at all — the empty-turn exemption is
what keeps it a completed turn.

`pi/live_smoke.jsonl` and `opencode/live_smoke.jsonl` are **recorded live turns**, captured
on the local driver against `azure/gpt-5.6-luna` with pi 0.85.1 and opencode 1.18.30,
by running `tests/live/harness/test_{pi,opencode}_live.py::TestSmoke` with `RECORD_STREAMS=1`.
They are the CLI's own bytes, scrubbed by `coder_eval.testing.scrub`. Each has its golden
beside it (below); `harnesses/coder_eval_{pi,opencode}/tests/test_*_recorded_streams.py` pin what a
golden cannot say, and the arithmetic is the oracle. Neither CLI writes a `system/init` line, so the
allowlist below has nothing to trim in them; what the scrub DOES reach there is every
provider-stamped id (`ses_`, `msg_`, `prt_`, `call_`, `resp_`, `fc_`, `rs_`) and every
signature-shaped field — Pi carries the provider's `encrypted_content` reasoning blob under
`thinkingSignature` and its message identity under `textSignature`, which is why the rule is the
field's shape and not the single name `signature`.

`grok-build/` holds six converted scenarios plus one recorded live turn. Five of the six are grok
1.0.112's own `streaming-json` lines, from captures on Azure AI Foundry (`grok-4.7`, chat
completions) and on Bedrock
(`us.xai.grok-4.7`, responses). `f_subagent` comes from the fixture
`grok_build_subagent_stream.jsonl` of coder_eval PR #280, a `grok-4.7` stream whose `usage` lines
carry no `signature`, from an endpoint that the fixture does not name. Its `available_commands`
line with an empty `availableCommands` list is the shape of that fixture; a grok 1.0.112 capture
writes a `tools` list there. Each host path is masked to
`/workspace`, each uuid has a stand-in, each `signature` has the scrub's stand-in and the Azure
resource host is `RESOURCE`. `e_error_after_generation` puts the 401 `error` line of a wrong key after one
generation of another capture, and `f_subagent` joins the text deltas of each reply into three
lines; the joined text does not change. `d_orphaned_tool` is the tail of a turn that the runner
stopped at its deadline while `sleep 40` ran: grok writes `end` with `stopReason: cancelled` and
no `usage`, and the call never resolves. `coder_eval_grok.decode.GrokDecoder` replays them, and
`harnesses/coder_eval_grok/tests/test_grok_decode.py` compares `f_subagent` with values read from
the stream by hand.

`grok-build/live_smoke.jsonl` is a **recorded live turn**, captured on the local driver against
the Azure AI Foundry deployment `grok-4.7` with grok 1.0.112, by running
`tests/live/harness/test_grok_live.py::TestSmoke` with `RECORD_STREAMS=1`. It is grok's own bytes,
scrubbed by `coder_eval.testing.scrub`. grok names its session folder after the working directory
with every `/` percent-encoded, and the scrub masks that spelling of each host path too.
`harnesses/coder_eval_grok/tests/test_grok_recorded_streams.py` pins the buckets it reports.

`freehand/` holds one recorded live turn and eleven streams from live runs of freehand 0.1.5 on a
local host, each the CLI's own `--json` lines and the records of its session journal
(`src: "follow"`, `stream: "journal"`; `i_no_key` has none) in a runner envelope: `a_single_text_turn` (Bedrock),
`b_tool_calls_resolved` (three
`bash` calls that exit 3, time out and exit 0), `c_resumed_turn` (that turn, then a `--resume` turn of
the same session, whose cumulative `result.usage` the decoder subtracts), `d_cached_turn` (both cache
buckets), `e_stopped_in_tool`, `f_auth_error_after_generation` (a wrong key), `g_reasoning_on_gateway`
(`deepseek.v3.2` through the LiteLLM proxy), `h_context_full`, `i_no_key` and `j_openai_tool_turn`
(the OpenAI provider on `api.openai.com`). `b_tool_calls_resolved_late` is
`b_tool_calls_resolved` with every journal line after the `result` line, so each generation and
each call waits for its record. Each session path, in the `--json` lines and in the journal
records, is masked to
`/workspace/.coder_eval/freehand/0f1e/`, as the scrub masks the agent HOME; Freehand writes no other
host path. The two key errors name the key variable, which the leak gate refuses, so that clause is
cut from each summary; the rest of each summary is as Freehand wrote it. Each turn has one
`stdin` line, the prompt as the runner tees it: for `d_cached_turn` and `h_context_full` only the
last line of a prompt that is mostly filler text. `e_stopped_in_tool` is a turn that the runner
stopped at its deadline while `sleep 47` ran: Freehand takes the SIGINT, exits 130 and writes no
`result`, and the call never resolves. `coder_eval_freehand.decode.FreehandDecoder` replays them.

`freehand/live_smoke.jsonl` is a **recorded live turn**, captured on the local driver against the
Anthropic API with `claude-haiku-4-5-20251001` and freehand 0.1.5, by running
`tests/live/harness/test_freehand_live.py::TestSmoke` with `RECORD_STREAMS=1`. It is Freehand's own
bytes and the records of its session journal, scrubbed by `coder_eval.testing.scrub`. The scrub
reads each `text` delta alone, so a date that Freehand splits across two deltas keeps its real
value. The leak gate also reads each delta alone: it refuses the capture when one delta holds a
whole home or root marker such as `/Users/`, and it does not see a path whose marker two deltas
cut (the backlog row "The leak gate and the date mask read each `text.delta` piece alone" records
the same gap for a key). `system_prompt` is UNSUPPORTED for Freehand, so no override can ask for a
reply with no path: when the gate refuses a capture, record it again. Each generation reads its usage from the journal, and
each call reads its status from the journal.
`harnesses/coder_eval_freehand/tests/test_freehand_recorded_streams.py` pins the buckets of each
generation and of the turn.

`codex/` holds eight converted Codex scenarios: `a_agent_message_only`, `b_command_execution`,
`c_reasoning_placeholder`, `d_cross_flush_is_error`, `e_orphan_tool`, `f_collab_fallback`,
`g_items_rebuild` and `h_no_turn_completed_crash`. Their source is duck-typed SDK
notifications rather than bytes, so the conversion **serialises** each payload field for field the
way `CodexHarness.serialise` writes a real one — a pydantic model dumped by field name — and the
header names `openai-codex` 0.156.1, which `coder_eval.testing.replay` refuses to replay without.
Two wire fields a real stream carries are **absent** rather than invented: `turn/started` and
the `thread_id` / `turn_id` every item notification really has. The conformance fake sends both
and the recorded live turns below carry them. A third, `thread/started`, never reaches a turn's
stream at all: it names no turn, and the SDK's router hands such a notification to its global
queue rather than to `handle.stream()`, so a real recording does not carry it either.

`codex/i_reemitted_usage.jsonl` is a **hand-written** stream in the notice order of a gpt-6-luna
nightly turn, where the app-server sends a usage notice again before each reconnect
(ADR 0018#codex-resent-usage-no-turn).

`codex/j_message_without_deltas.jsonl` is a **hand-written** stream with the header and runner
lines of `a_agent_message_only`: an agent message completes with text and no delta before it, as
an async question does, and then a reply streams in a delta
(ADR 0018#codex-message-text-without-deltas).

`antigravity/` holds six converted Antigravity scenarios. Their source is duck-typed
`Step` objects with plain strings for the SDK's enums, so the conversion writes each one in the shape
`LocalConnectionStep.model_dump(mode="json")` gives a real step, and the header names
`google-antigravity` 0.1.24, the pinned SDK: replay refuses a stream that names another version.
Every field the source steps do not carry — `structured_output`, the
`http_code` of an error, a tool call's `canonical_path`, `parent_trajectory_id`, `depth` — takes
the model's default. A step's `usage_metadata` is `null`, as 0.1.18 to 0.1.24 leave it; the usage the source
step carries is a rise of the `coder_eval/usage` reading stored after it (arch#antigravity). Every
stream ends in `coder_eval/idle`, because a completed turn's drive stores it.

`antigravity/live_smoke.jsonl` is a **recorded live turn**, captured on the local driver against
`gemini-3.5-flash-lite` with `google-antigravity` 0.1.24, by running
`tests/live/harness/test_antigravity_live.py::TestSmoke` with `RECORD_STREAMS=1`. That turn asks for
a one-word reply that names no path (`RECORD_OVERRIDES`): the reply streams in deltas, and
`coder_eval.testing.scrub` masks a host path only whole, so a delta that cuts the workspace path is refused.
`harnesses/coder_eval_antigravity/tests/test_antigravity_recorded_streams.py` pins the buckets it
reports and the one it leaves unmeasured.

`codex/live_smoke.jsonl` and `codex/live_subagent.jsonl` are **recorded live turns**, captured
on the local driver against `gpt-5.6-luna` through a custom provider, with `openai-codex`
0.156.1 and its `codex-cli` 0.156.1, by running `tests/live/harness/test_codex_live.py` with
`RECORD_STREAMS=1`. `codex/live_subagent_v2.jsonl` is the same sub-agent task against
`gpt-5.6-terra`, which spawns through multi-agent v2: its spawn is a `subAgentActivity` item
whose `agent_path` is Codex's agent-tree name `/root/<name>`, which the leak gate passes
(`coder_eval.testing.scrub`). Each line is one notification `CodexHarness.serialise` stored, and the
sub-agent turn ends in the two `coder_eval/rollout` lines `drive` mined from the child's rollout.
`harnesses/coder_eval_codex/tests/test_codex_recorded_streams.py` pins what each replays to. The scrub reaches three shapes here that
the other kinds' recordings do not: a provider id whose base62 body has no digit, Codex's own
epoch-SECONDS `turn.started_at`/`completed_at` and `thread.created_at`/`updated_at`/`recency_at`
(on a ladder of their own, so a second scrub moves no millisecond stamp), and — through the recorder — the custom
endpoint's host beside the key. A command item's `process_id` (a host pid nothing reads) and a
local `/bin/zsh` command line are left as recorded (arch#recording-scrub).

`claude-code/` holds nine converted Claude scenarios. Their source is
duck-typed SDK objects rather than bytes, so the conversion **serialises** them into the stream-json
lines Claude Code itself writes (ADR 0017). Five fields are therefore synthetic, because the source
objects do not carry them: `uuid`, `session_id`, the zero `duration_ms`/`duration_api_ms`, the
`parent_tool_use_id` of a `user` or `stream_event` line (always `null`: every converted scenario
is main-thread there), and the usage keys a scenario left out, which the real CLI always names.
coder-eval builds `agent_output` from the streamed text, so no scenario pins a
`_format_messages` fallback. Six scenarios (`a`–`f`) end in a `result` line; `h1`, `h2` and `i` are the exception
scenarios, so what they record is how the RUNNER ended the turn. `h1` and `i` timed out, so they
carry `deadline_expired`, `interrupt_sent`, `reap_done` and `process_exited` with an `attempt_ended`
of outcome `TIMEOUT`; `h2` was a plain non-zero exit, so it carries `process_exited` alone and an
`attempt_ended` of outcome `CRASHED`.

Three further `claude-code/` files are **recorded live turns** rather than conversions:
`live_hello_date.jsonl`, `live_subagent.jsonl` and `live_tool_call_cap.jsonl`, captured
against Claude Code 2.1.278 on the local driver with `claude-agent-sdk` 0.2.124 and
`claude-haiku-4-5-20251001`, by running `tests/live/harness/test_claude_live.py` with
`RECORD_STREAMS=1`. They are the CLI's own bytes, scrubbed by `coder_eval.testing.scrub`.

`claude-code/live_dialog.jsonl` and `pi/live_dialog.jsonl` are the **multi-turn**
recordings: one simulated dialog each, captured on the local driver by running
`tests/live/harness/test_dialog_live.py` with `RECORD_STREAMS=1`, with `azure/gpt-5.6-luna`
playing the user (arch#dialog). Each holds two turns of `tasks/python_cli_simulated_judged`, and
turn 2 is a NEW process resuming turn 1's session. What opened each turn is NOT in them: a user
utterance is host state and no stored line is one, so the plugin replays are told it through
`coder_eval.testing.UserTurn`. Claude's CLI is prompted over a teed `stdin`, so its recording
does hold the prompt as a `stdin` line, and
`harnesses/coder_eval_claude/tests/test_recorded_streams.py` compares the utterances it replays
with against that; Pi is prompted by an argv token and can make no such check.

`claude-code/live_billing_error.jsonl` is a recorded **billing refusal**: one replicate of
`tasks/sentiment_classification.yaml` against Claude Code 2.1.286 on the local
driver, on an API key with no credit, scrubbed by `coder_eval.testing.scrub`. The CLI's
API-error `assistant` line carries `error: billing_error` and a `request_id` (scrubbed to a
stand-in), and its `result` line carries `api_error_status: 400`. It is the real-bytes proof that
the decoder reads the request id onto the `HarnessError` (ADR 0006).

`claude-code/live_broken_after_block.jsonl`, `live_broken_before_block.jsonl` and
`live_auto_compaction.jsonl` are Claude Code 2.1.358's own bytes against a **local stub of the
Messages API**, so the model names, the replies and the usage come from the stub and no model ran.
They hold what a live run cannot produce on demand: a stream that breaks after a finished block, a
stream that breaks before one, and an automatic compaction. Each has the runner's
`stream_opened`, `attempt_started` and `attempt_ended` lines only, put around the CLI's lines, and
is scrubbed by `coder_eval.testing.scrub`.

What the scrub does is arch#recording-scrub, and why is ADR 0009#live-recording-scrubbed-beside. In short: every session id and
uuid has a stable stand-in, every host path is masked to `/workspace` in all four spellings a
stored line uses it, the host name, the `claude-<uid>` directory, every pid, every epoch stamp and
the CLI's own `timestamp` get stand-ins (the last so an embedded stamp shares the basis `t` is
respaced on), every provider-stamped `<prefix>_<base62>` id gets one of its own, and every
signature-shaped field is replaced because what it carries is account-scoped: Claude's protobuf
embeds the recording account's organisation id, and Pi's is the provider's reasoning ciphertext.
The recorder also hands the gate the VALUES of the credential variables it gave the child, because
no pattern can name an undelimited hex or base64 key; a dialog adds the values of the second model
it paid to play the user. A refusal masks those values in the excerpt it quotes and hides its own
frames from a pytest traceback, because a run with `--showlocals` prints every local and a gate
protecting a credential may not print it. The `control_response` handshake line, the `rate_limit_event` line
and every `system` line whose subtype begins `hook_`
are **dropped** and the `system/init` line is cut to an **allowlist** — the handshake and the init
line are the recording host's own command, skill, plugin, agent and model inventory, the rate
limit line is the account's plan state, and a `hook_*` line republishes whatever a `SessionStart`
hook declared in the machine's own settings printed — on one host a marketplace clone naming a
git remote, a cache path and a token it could not find. The decoder reads none of the four. `system/init` keeps
`session_id`, `model`, `permissionMode`, `claude_code_version`, `cwd`, `uuid` and `mcp_servers`,
plus a synthetic five-entry `tools` list (one `mcp__fixture__ping`) and a one-entry `skills` list,
so the replay still fills `Applied.mcp_tools` and `Applied.skills_listed` without publishing an
inventory — `test_recorded_streams.py` asserts both on the replay, so that claim is checked and
not just written down.

The scrub works on **reassembled** content: the CLI streams a tool input a few characters at a
time, so it joins each content block's fragments, scrubs the joined text and cuts it back into the
same fragments. A block is named by the thread that streamed it and by its index, never by the
index alone: two threads share an index, and a run that took both would join neither one's text.
Its leak check runs over the joined text as well as over each line, and raises rather than
asserting. `tests/unit/testing/test_scrub.py` tests the scrub, and
`tests/unit/live/test_recorded_fixtures.py` re-reads every committed recording through that same
gate. `harnesses/coder_eval_claude/tests/test_recorded_streams.py` pins what each one replays to
(ADR 0029#decoder-output-data-one): what a golden cannot say. Each has its golden beside it (below), derived from the
recording: the oracle for a real turn is the arithmetic.

Every stream has `<stream>.expected.json` beside it: the facts its decoder said per stored line and
per `finish`, and the trajectory its replay gives (`coder_eval.testing.goldens.assert_stream_golden`;
`test_stream_goldens.py` runs them all, and fails a stream without a golden or a golden without a
stream). After an intended decoder change, regenerate them with
`UPDATE_SNAPSHOTS=1 uv run pytest tests/contract/harness/test_stream_goldens.py -n 0` — at `-n 0`,
because a regeneration under xdist races the pairing check — and review the diff as code.
