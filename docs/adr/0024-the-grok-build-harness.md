# 0024. The Grok Build harness

## Context

`harnesses/coder_eval_grok` holds the `grok-build` kind, which runs xAI's `grok` CLI as a `cli`
harness behind the `[grok-build]` extra. grok speaks the OpenAI formats, reads its key and endpoint
from its own `config.toml`, keeps its sessions under `GROK_HOME`, and writes the tool calls of a
generation after its `usage` line.

## Decision

- <a id="grok-reads-route-like-claude"></a>**Grok Build honours the route.** On the direct route
  grok calls the OpenAI-compatible endpoint that `GROK_BASE_URL` names, on Bedrock the regional
  `bedrock-runtime` OpenAI endpoint, and on LiteLLM the proxy's Chat Completions with the cost
  header (`launch.py::endpoint`). The endpoint is a host setting (ADR
  0009#key-endpoint-host-setting); on the direct route `plan` also refuses a `GROK_BASE_URL` that
  ends in an API path, because grok adds that path itself. grok's session-title requests are not in
  its stream, so the contract sets `hidden_model_calls` and a rate-card cost is a floor (ADR
  0008#rate-card-price-complete). A turn that the LiteLLM join credits records the proxy's bill as
  complete, which on a proxy with a wildcard route does not hold these requests.
- <a id="grok-key-in-exec-env"></a>**The grok key is a `credential_variables` name in the exec
  env.** grok reads its key only from the variable that `env_key` names in `config.toml`, and it
  reads no stdin when it gets `--prompt-file`. So the first stdin line cannot carry the key
  (ADR 0009#cli-credentials-first-stdin-line), and `GrokSettings` has no credential field.
- <a id="grok-home-per-replicate"></a>**Each turn uploads `config.toml` and the prompt file into the
  instance's own `GROK_HOME`, `.coder_eval/grok/<id>`** (ADR 0018#each-instance-own-home). Every
  launch passes `--trust`, because without it grok loads no workspace `AGENTS.md` and no project
  rules.
- <a id="grok-reasoning-by-signature"></a>**The decoder reads the reasoning convention from each
  `usage` line and from the vendor of the model.** A line with `signature` counts the reasoning
  tokens inside `output_tokens`. A line without it follows the model's vendor: an xAI model, whose
  id names `grok`, reports the reasoning apart, and the decoder adds it to the output; every other
  model counts it inside. The model comes from `Requested.model` (ADR
  0003#decoder-learns-requested-before-lines); with no model the decoder adds the reasoning.
  `end.total_tokens` excludes the reasoning on each endpoint, so it cannot tell the conventions
  apart. The rule is exact on the measured endpoints (`decode.py::reports_reasoning_apart`), but an
  xAI deployment with no `grok` in its name under-counts the output.
- <a id="grok-error-from-status"></a>**The kind of a grok error comes from the `http_status` of its
  `Internal error:` JSON body, through the shared status table, else `AGENT_CRASH`.** A message with
  no such body, such as `Not signed in`, is `AGENT_CRASH`.
- <a id="grok-deny-by-class"></a>**A denied `Bash` adds `--deny Bash`, and `--deny Edit` is added
  only when both `Write` and `Edit` are denied.** grok's deny rules work by class (`contract.py`).
  Its `monitor` tool runs a shell, so a deny of the tool names alone lets the model write through it
  (measured). Its `edit` class holds both write-shaped tools, so a deny of `Write` alone must not
  deny `Edit`. An allowlist that maps to no native tool is refused at `plan`, because `--tools ""`
  grants every tool.
- <a id="grok-image-opt-in"></a>**The framework image installs grok only when the build arg
  `INSTALL_GROK` is not empty, pinned and checksummed.** The download comes from x.ai and not from a
  registry, so the default image build of each pull request does not do it. The image has no grok
  label, because the runner's version probe already refuses an image without grok.

## Alternatives rejected

- **A sticky "reasoning > output" heuristic for the grok token convention.** One Azure run
  reported reasoning 15 and output 30 with no `signature`, so the reasoning was apart from the
  output. The heuristic reads that line as reasoning inside the output, and drops the reasoning
  from the output count.
- **`api_backend = "messages"` on the gateway.** It works (measured), but the decoder, its goldens
  and the direct route are on Chat Completions.
- **A grok agent that owns its process, its config validation and its egress.** The runner and the
  environment own them here.

## Consequences

- A grok bump edits the version and the two checksums in `docker/Dockerfile`, and measures the
  reasoning convention of each endpoint again.
