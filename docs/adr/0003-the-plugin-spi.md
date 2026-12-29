# 0003. The plugin SPI, the registries and the harness base classes

## Context

A harness, a criterion or a workspace builder step can live outside the core package. Each class a
plugin registers is code that the resolver and the runner trust. A plugin that fails to load must
not become a kind that is silently missing.

## Decision

- <a id="three-entry-point-groups"></a>**Three entry-point groups, one registry each, read by one
  loop that refuses a broken plugin.** They are `coder_eval.harnesses`, `coder_eval.criteria`
  and `coder_eval.workspace`. A failed import, a name claimed twice and a class
  that fails its registry's checks are named errors at load; a refused group registers nothing,
  except criteria (ADR 0032#broken-package-refuses-its-type).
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
  default, because each default silently changes a guard: it refuses an unpriced `max_usd`, disarms
  the stall watchdog, or gives the agent no route.
- <a id="harness-without-route-gets-none"></a>**A harness without a route gets none at `plan`.** A
  contract that sets `honours_route=False` gets `routes.agent = None`, and `plan.json` records no
  agent route. Its judge and simulator routes are resolved as for any task (ADR
  0031#evaluation-backend-set-apart). The `none` kind is one such contract.
- <a id="route-kind-is-backend"></a>**A route's kind is the name of its backend.** Each route
  model's `kind` is an `ApiBackend` member, so a record says `direct`, `bedrock` or `litellm`, as
  `--backend` and `API_BACKEND` do, and no harness's record names a vendor that it did not call.
- <a id="gateway-serves-both-formats"></a>**The LiteLLM gateway serves every wire format, and each
  harness speaks its own.** The proxy answers each format on the one `LITELLM_BASE_URL`, so a route
  carries no format: the harness kind decides it.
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
  turns only from `LaunchSpec.dialog`.** Per-task data cannot say so, because the same task
  runs under kinds that refuse an unknown field.
- <a id="harness-names-effective-model"></a>**A harness names the model it launches with.**
  `Harness.effective_model(config, route, harness_settings)` returns the model a launch pins; the
  base returns `agent.model`. A kind whose launch fills in or rewrites a model from a route or a
  setting overrides it with the function its launch calls, so the record and the wire cannot differ.
  `Requested.model` holds it (ADR 0008#max-usd-no-price). `plan` stores it in
  `TaskPlan.effective_model`; execute reads the stored value and does not call `effective_model`
  again, so a resume under other settings changes the plan digest and is refused.
- <a id="decoder-learns-requested-before-lines"></a>**A harness learns the run's `Requested` before
  it decodes a line.** `Harness.prepare_decoding(requested)` gets the `Requested` of the replicate,
  whose `model` is the value of `effective_model`, once before the first line, so a live fold and
  `aggregate --rederive` decode a stream alike. A kind whose stream does not say what its decoding
  needs, but whose launch pins it, reads it here; `decode` stays pure (R10).
- <a id="contract-resolved-at-plan"></a>**The contract is resolved at `plan` and recorded.**
  `Harness.contract_for(config, settings, harness_settings)` gives the contract that one config runs
  under; the default is the class's `contract`. `plan` calls it once for each task and variant, with
  the config as the layers merged it (before lenient mode drops a field) and the run's settings, and
  records the result in `TaskPlan.harness.contract`. Every later reader reads that copy, so a stored
  run is read under the contract it ran under, not under the class installed now.
- <a id="resolved-contract-stays-within-class"></a>**A resolved contract passes the registration
  checks and stays within the class constant.** The checks of ADR 0003#contract-sets-reports-cost and ADR
  0003#unset-permission-mode-bypasspermissions, the credential-name suffix rule and the tool-map
  rule run on it, and it must validate as a `HarnessContract`. It names the same `credential_variables`
  in any order, a subset of `home_files`, a subset of `login_files`, and the same `sdk_package`,
  because readers with no config (the credential union, `probe`) read the class constant. A
  failure is a `HarnessRegistryError` that names the kind, and it stops the plan.
- <a id="entry-without-contract-not-run"></a>**An entry that records no contract is not run under
  the installed class.** `require_contract` refuses it at the task boundary: `execute` records the
  row `BUILD_FAILED`, and `aggregate --rederive` keeps its records and counts it skipped. `plan`
  records a contract for every entry it resolves, and `run --resume` compiles again.
- <a id="preflight-stays-where-no-row"></a>**A preflight stays a preflight when no contract row
  refuses its case.** A row refuses an agent field or a run limit; no row refuses a backend, a
  setting, a model name or an installed version. So a preflight of such a case stays, and so does
  one where a row would make lenient mode drop the field (`plugins`) instead of refusing it.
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
- **A model fact from the adapter for a harness that reports none.** A made-up value would hide a
  vendor change.
- **A plugin that reads `os.environ` itself.** It bypasses the `.env` load, so a run would see
  settings that no record names.
- **The 0.12.x working-directory prefix** (`Your working directory is: <sandbox>`). The 0.12.x
  sandbox path holds the task id, which can name the answer. A neutral line is not added either: on
  Haiku, 30 runs per arm gave 2/30 passes as authored and 0/30 with either line.
- **The 0.12.7 kinds in the 0.20 records.** `anthropic_direct` names a vendor that a Grok
  Build run does not call, and `aws_bedrock` is a second spelling of `bedrock`.
- **A wire-format field on the route.** It repeats what the harness kind decides, and the proxy
  does not need it.
- **A resolved `credential_variables` that drops a name.** On a local driver the agent would
  inherit the dropped name.

## Consequences

- A third-party harness that fails a registration check, has a permission default outside its
  contract, or has a credential off the suffix rule is refused at load, with the kind named.
- A kind with a range whose CLI or SDK is missing ends `BUILD_FAILED` before the workspace is built.
