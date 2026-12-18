# 0003. The plugin SPI, the registries and the harness base classes

## Context

A harness, a criterion or a workspace builder step can live outside the core package. Each class a
plugin registers is code that the resolver and the runner trust. A plugin that fails to load must
not become a kind that is silently missing.

## Decision

- <a id="three-entry-point-groups"></a>**Three entry-point groups, one registry each, read by one
  loop that refuses a broken plugin.** The groups are `coder_eval.harnesses`, `coder_eval.criteria`
  and `coder_eval.workspace`. An entry point that does not import, a name claimed twice and a class
  that fails its registry's checks are named errors at load; a refused group registers nothing.
- <a id="entry-points-one-list"></a>**The entry points are the one list of kinds.** A plugin imports
  only the SPI, and R07 refuses a harness kind name in core code. `load_harnesses()` installs each
  class's `config_model` into `schema`; a process that imported `schema` alone cannot build an
  `agent:` block: it gets a `LookupError` that names `load_harnesses()`.
- <a id="harness-builds-exactly-one"></a>**A harness builds on exactly one of two bases, and the
  base says how the runner drives it.** `CliHarness[D]` launches a `CliLaunch | None`;
  `AdapterHarness[D]` launches an `AdapterLaunch`. A launch of the wrong type is a pyright error,
  and `TurnAttempt._arm` refuses it as `AGENT_CONFIG_ERROR` before anything starts.
- <a id="refusal-depends-only-spec"></a>**A refusal that depends only on the spec is raised in
  `launch`.** There it is `AGENT_CONFIG_ERROR`, which is not retried; in the adapter's turn it comes
  after the turn request was sent, so it is `AGENT_CRASH`, which is retried.
- <a id="contract-sets-reports-cost"></a>**A contract sets `reports_cost`, `stall_seconds` and
  `honours_route` explicitly.** Registration refuses a contract that leaves one of them to its type
  default, because each default silently turns off a guard: `reports_cost=False` refuses `max_usd`,
  `stall_seconds=None` disarms the stall watchdog, and `honours_route=False` gives the agent no
  route, so `--backend` never reaches its model calls.
- <a id="harness-without-route-gets-none"></a>**A harness without a route gets none at `plan`.** A
  contract that sets `honours_route=False` gets `routes.agent = None`, so no cost nonce, no cost
  join, no gateway budget check and no proxy probe applies to it, and `plan.json` records no agent
  route. Its judge and simulator routes are resolved from the backend, as for any task. The `none` kind is one such contract.
- <a id="route-kind-is-backend"></a>**A route's kind is the name of its backend.** Each route model's
  `kind` is an `ApiBackend` member, so a record says `direct`, `bedrock` or `litellm`, as
  `--backend` and `API_BACKEND` do, and no harness's record names a vendor that it did not call.
  Only `pipeline/legacy` holds the 0.12.7 names of the three kinds (`anthropic_direct`,
  `aws_bedrock`, `litellm`), in one table that `migrate` reads and the Evalboard bridge writes.
- <a id="gateway-serves-both-formats"></a>**The LiteLLM gateway serves both wire formats, and each
  harness speaks its own.** The proxy answers Anthropic Messages (`/v1/messages`) and OpenAI Chat
  Completions (`/v1/chat/completions`) on the one `LITELLM_BASE_URL`. A route carries no format:
  Claude Code speaks Messages and Grok Build speaks Chat Completions, and each sends the `x-ce-cost`
  header (ADR 0008#proxy-join-core).
- <a id="version-probe-cannot-read"></a>**A version the probe cannot read fails a declared range.**
  `TurnRunner.open` writes `StreamOpened` first, with the version found (`null` when none). Then,
  when the contract names a `version_range`, it raises `HarnessVersionError` for a version outside
  it or a `None` version, and the row ends `BUILD_FAILED` before the workspace is built.
- <a id="unset-permission-mode-bypasspermissions"></a>**The unset `permission_mode` is
  `bypassPermissions`, or `None` where the harness has no modes.** A kind whose contract row is
  `UNSUPPORTED` overrides the default to `None`, so the record never names a mode the harness does
  not read. Registration refuses a default outside the contract.
- <a id="registration-refuses-plugin-credential"></a>**Registration refuses a plugin credential that
  the redactor would miss.** It refuses a `CREDENTIAL` field with an environment name (its own, or
  one an alias spells) that `is_credential_name` does not match. So the redactor covers a plugin
  credential by the suffix rule, with no global install.
- <a id="session-reads-plugin-settings"></a>**The session reads the plugin settings once, from the
  process environment.** `Session.from_environ` builds them only when it also loads `Settings`,
  after `.env`; a caller that passes `settings` passes `harness_settings` or gets an empty map, so
  it never reads the developer's shell.
- <a id="harness-maps-each-canonical"></a>**A harness maps each canonical name or lists it as having
  no equivalent.** `ToolNameMap.from_inverse` refuses a name in neither or both, so a harness that
  misses a new name fails at import. A name with no equivalent allows and denies nothing.
- <a id="harness-learns-dialog-from-spec"></a>**A harness learns that a simulated user drives the
  turns only from `LaunchSpec.dialog`.** A harness that answers its agent's questions itself must
  hand them to the simulated user, and per-task data cannot say so, because the same task runs under
  kinds that refuse an unknown field.
- <a id="harness-names-effective-model"></a>**A harness names the model it launches with.**
  `Harness.effective_model(config, route, harness_settings)` returns the model a launch pins; the base
  returns `agent.model`. A kind whose launch fills in or rewrites a model from a route or a setting
  overrides it with the function its launch calls, so the record and the wire cannot differ.
  `Requested.model` holds it: the rate card tries it first for a turn that runs one model, before
  the models that the turn names, and the `max_usd` check reads it (ADR 0008#max-usd-no-price).
- <a id="prompt-sent-as-written"></a>**The agent receives the task's prompt as written.** The core
  adds no line to `LaunchSpec.prompt`; a harness may add its own environment note, such as the
  sandbox that its agent works in. A line that the core adds reaches every kind,
  and a path in it can name the task, which on a routing task names the skill to pick.
- <a id="stored-line-readers-written"></a>**The stored-line readers are written once, in the
  kernel.** A decoder is pure (R10), so a value no reader can read gives `None` or an empty object,
  never an exception. `token_count` has no default for `absent`, so each decoder states whether an
  omitted bucket is `0` or `None`.

## Alternatives rejected

- **A `pkgutil` scan or a decorator registry.** Neither lets an installed package register a kind,
  and both can skip a broken module silently.
- **A static map of built-in harnesses beside the schema's kind configs.** A third-party kind could
  not join two hand-written lists.
- **`acceptEdits` as the unset `permission_mode`.** Pi, OpenCode and Antigravity would run with full
  access while the record says `acceptEdits`.
- **A model fact from the adapter for a harness that reports none.** `Applied` holds what the
  harness reported; a made-up value would hide a vendor change, and the plan check would still not
  see it.
- **A plugin that reads `os.environ` itself.** It bypasses the `.env` load, so a run would see
  settings that no record names.
- **The 0.12.x working-directory prefix** (`Your working directory is: <sandbox>`). The 0.12.x
  sandbox path holds the task id, which names the skill that a routing task expects or the behaviour
  that a task grades (a permission stop, a refusal), so the prefix puts the answer in the prompt. A
  neutral line (the build root, no task id) is not added either:
  on Haiku, 30 runs per arm gave 2/30 passes as authored and 0/30 with either line, so no data
  shows that it helps.
- **The 0.12.7 kinds in the 0.20 records.** `anthropic_direct` names a vendor, so with it a Grok
  Build record says that it calls Anthropic, and `aws_bedrock` is a second spelling of the backend
  `bedrock`.
- **A wire-format field on the route.** It repeats what the harness kind decides, and the proxy
  does not need it.

## Consequences

- A third-party harness that fails a registration check, has a permission default outside its
  contract, or has a credential off the suffix rule is refused at load, with the kind named.
- A kind with a range whose CLI or SDK is missing ends `BUILD_FAILED` before the workspace is built.
