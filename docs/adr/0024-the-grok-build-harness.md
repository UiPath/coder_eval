# 0024. The Grok Build harness

## Context

`harnesses/coder_eval_grok` holds the `grok-build` kind, which runs xAI's `grok` CLI as a
`cli` harness behind the `[grok-build]` extra. grok speaks the OpenAI formats, reads its key
and endpoint from its own `config.toml`, keeps its sessions under `GROK_HOME`, and writes the
tool calls of a generation after its `usage` line.

## Decision

- <a id="grok-reads-route-like-claude"></a>**Grok Build honours the route.** On the direct route,
  grok calls the OpenAI-compatible endpoint that `GROK_BASE_URL` names (default
  `https://api.x.ai/v1`, the Chat Completions API) with the key in `GROK_API_KEY`. On the Bedrock
  route, grok calls the regional `bedrock-runtime` OpenAI endpoint with the Responses API, and the
  launch env gets `AWS_BEARER_TOKEN_BEDROCK` from the settings, as Claude Code gets it. The agent
  model gets the `xai.` qualifier and then the inference profile of the region. grok reads
  `route.model` only on the LiteLLM route, when `agent.model` is not set. On the LiteLLM route, grok
  calls `<LITELLM_BASE_URL>/v1` with Chat Completions, the key in `LITELLM_AUTH_TOKEN` and the
  `x-ce-cost` header in the model's `extra_headers`. grok's two session-title requests ask the
  proxy for `grok-4.6` without that header. The shipped proxy config does not serve `grok-4.6`, so
  they fail with no bill, and the recorded cost is the whole bill (measured). A proxy config with a
  wildcard route serves them and bills them, and the join does not see these bills. A live smoke turn with `deepseek.v3.2` on the proxy completed and passed: its
  cost is `proxy_actual`, USD 0.057 for 6 calls, and the proxy's records add up to the turn's tokens
  (89594 input, 801 output, no cache). The endpoint is a setting and not a task field, because a
  stored file must not choose the host that gets the key (ADR 0009). grok saves its endpoint in the
  `config.toml` of its home, so `plan` checks it with `coder_eval.spi.base_url_problem`: on the
  direct backend it refuses a `GROK_BASE_URL` that is not an http(s) URL with a host, that has a
  malformed host or port (port 0 included), or that carries a user name, a password, a query or a
  fragment, and on the LiteLLM backend a set `LITELLM_BASE_URL` with the same rule. On the direct
  backend it also refuses a `GROK_BASE_URL` whose path ends in `/chat/completions` or `/responses`
  (a trailing `/` is ignored), because grok adds the API path itself. The message does not repeat
  the URL.
- <a id="grok-key-in-exec-env"></a>**The grok key is a `credential_variables` name in the exec
  env.** grok reads its key only from the variable that `env_key` names in `config.toml`, and it
  reads no stdin when it gets `--prompt-file`. So the first stdin line cannot carry the key
  (ADR 0009#cli-credentials-first-stdin-line), and `GrokSettings` has no credential field.
- <a id="grok-home-per-replicate"></a>**Each harness instance mints its own `GROK_HOME` folder under
  the agent HOME, and each turn uploads `config.toml` and the prompt file into it.** On tempdir the
  agent HOME is the host HOME, so two replicates must not share one config. A resumed turn finds
  its session because the folder does not change between the turns of one replicate.
  Every launch passes `--trust`, because without it grok loads no workspace `AGENTS.md` and no
  project rules.
- <a id="grok-generation-held-to-tools"></a>**The close of a grok generation waits from its `usage`
  line until the next model-side line of its thread.** grok writes the tool calls of a generation
  after its `usage` line. The close also occurs at the end of the call that spawned the thread, at
  `end`, at `error` and at `finish`.
- <a id="grok-reasoning-by-signature"></a>**The decoder reads the reasoning convention from each
  `usage` line.** A line with `signature` counts the reasoning tokens inside `output_tokens`; a
  line without it reports them apart, and the decoder adds them to the output. `end.total_tokens`
  excludes the reasoning on each endpoint, so it cannot tell the two conventions apart. The rule is
  exact on the measured endpoints, Azure with Chat Completions and Bedrock with the Responses API,
  because the Bedrock route uses the Responses API and the direct route uses Chat Completions. An
  endpoint that counts the reasoning inside `output_tokens` and sends no `signature` over-counts the
  output by the reasoning tokens.
- <a id="grok-error-from-status"></a>**The kind of a grok error comes from the `http_status` of its
  `Internal error:` JSON body, through the shared status table, else `AGENT_CRASH`.** The decoder
  never reads a kind from the message text. A message with no such body, such as `Not signed in`,
  is `AGENT_CRASH`.
- <a id="grok-deny-by-class"></a>**A denied `Bash` adds `--deny Bash`, and `--deny Edit` is added
  only when both `Write` and `Edit` are denied.** grok's `monitor` tool runs a shell, so a deny of
  the tool names alone lets the model write through it (measured). grok's `edit` class holds both
  `write` and `search_replace`, so a deny of `Write` alone must not deny `Edit`. An allowlist that
  maps to no native tool is refused at `plan`, because `--tools ""` grants every tool.
- <a id="grok-image-opt-in"></a>**The framework image installs grok only when the build arg
  `INSTALL_GROK` is not empty, pinned and checksummed.** `make docker-image` gives the build arg
  only for `INSTALL_GROK=1`, so `make docker-image INSTALL_GROK=0` builds no grok, and a direct
  `docker build --build-arg INSTALL_GROK=0` installs it. The download comes from x.ai and not from
  a registry, so the default image build of each pull request does not do it. The image has no grok
  label, because the runner's version probe already refuses an image without grok.

## Alternatives rejected

- **A sticky "reasoning > output" heuristic for the grok token convention.** One Azure run
  reported reasoning 15 and output 30 with no `signature`, so the reasoning was apart from the
  output. The heuristic reads that line as reasoning inside the output, and drops the reasoning
  from the output count.
- **`api_backend = "messages"` on the gateway.** It works (measured), but the decoder, its goldens
  and the direct route are on Chat Completions.
- **Porting PR #280's grok agent.** It owns its process, its config validation and its egress,
  which the runner and the environment own here.

## Consequences

- Grok Build is `cli`. It reads back the model from the one key of `end.modelUsage`, and the
  `http_status` of its error body names the error kind.
