# 0008. Usage, pricing, cost and budgets

## Context

A turn's usage and cost go into the record and into the `run_limits` budgets that the monitor checks
while the turn runs (`arch#turnmonitor`). The harnesses report cost in different ways, a gateway
route bills through the LiteLLM proxy, and one turn can run two or more models. The record and the
cap must agree, and a cost cap that nothing can price must not let the agent spend without a limit.

## Decision

- <a id="one-price-rule-serves"></a>**One price rule serves the record and the cap.**
  `kernel/pricing.py::price_attempt` prices and splits every attempt, for every harness. The reducer
  prices each closed entry with it, and the monitor reads the open attempt's price through
  `TurnReducer.open_cost()`, so a run that stopped on cost records the cost that stopped it.
- <a id="rate-card-price-complete"></a>**A price says whether it is the bill.** `Cost.complete` is
  false when the number is a floor: a rate-card price whose `uncached_input` or `output` is
  unmeasured, or whose rate is a per-request estimate, or a price of a harness that makes model calls
  that its stream does not show (`HarnessContract.hidden_model_calls`). A model id under a router
  prefix (`kernel/pricing.py::ROUTER_PREFIXES`, `openrouter/`) is a per-request estimate, whatever
  key priced it: the route of the call decides, not the key. Tokens that no rate prices are unmeasured
  (`usd=None`), also when the harness reported `0.0` (R04). An unmeasured cache bucket prices as
  nothing and does not make the price a floor.
- <a id="fresh-input-never-clipped"></a>**The fresh input of a count that holds the cache is
  unmeasured when it cannot be measured, and is never clipped.**
  `kernel/stored_line.py::fresh_input` gives `None` when the count or a bucket is unmeasured, or the
  buckets exceed the count (R04). Every reader calls it and states which buckets its source holds in
  the input, and whether an omitted key is an absent bucket or an unreported one. Under a
  per-generation or per-step contract, the reducer refuses a main-thread generation whose fresh
  input is unmeasured, so the turn crashes.
- <a id="row-complete-covers-every-part"></a>**A row's `cost_complete` covers every part of its
  total.** It is false when the agent's cost, a judge's cost or the simulator's cost is a floor. The
  simulator is priced with `price_turn` per call, over that call's usage and its pinned model, as a
  judge prices each reply; a call that raised is a floor, because a try that timed out can be billed. A proxy record group that matches no turn makes the cost incomplete,
  because its spend is not booked. A dialog whose criteria ran after each turn (`every_turn`,
  `both`) and whose task plans an enabled judge is a floor too, whatever its last grade holds,
  because the between-turn judge calls are not booked.
- <a id="dialog-token-budget-floor"></a>**A dialog's token budget counts the uncached input and the
  output, and a count that nobody measured counts as 0 with a warning.** `simulation.max_total_tokens`
  reads these two buckets of each agent turn and of each simulator call. A simulator call
  caches its prompt and the dialog so far. A cached part is priced and recorded, but the budget
  counts neither its write nor its read. When the budget reads an unmeasured count of
  an agent turn or of a model that plays the user, the driver logs one WARNING per dialog: the total
  is a floor. The warning never stops the dialog, and a dialog with no budget gets none. The trajectory
  keeps each unmeasured count as `None` (R04).
- <a id="split-kept-only-adds"></a>**A split by model is exact or absent.** A turn that ran two or
  more models records `by_model` only when the split adds up to the turn's usage in the four priced
  buckets with no negative bucket. The split clamps nothing and guesses no model, because a wrong
  split prices a model at the wrong rate with no sign of it. Only the share keyed by the main
  thread's model takes the requested model's rate; every other key is priced by its own id, and a
  key that the card does not know leaves the turn unpriced, unless the harness reports the turn's
  cost. So a split never turns an unenforceable `max_usd` into an enforced floor.
- <a id="proxy-join-core"></a>**The proxy cost join is core.** `pipeline/cost_join.py` holds the
  join and `kernel/cost_tag.py` holds the header, so a run on a gateway route gets its real bill
  without the `[uipath]` extra. A proxy credit is all or nothing per attempt. The proxy callback
  lives in `tools/litellm_proxy/`, outside the package, in a uv project with its own `uv.lock`.
- <a id="atif-final-cost-extension"></a>**ATIF `final_metrics.total_cost_usd` is the trajectory's
  extension cost.** The reducer and the proxy cost join write both from one `total_cost` roll-up, so
  an ATIF reader such as Harbor reads the cost that coder-eval records. It is `None` when the cost is
  unmeasured (R04), and the measured part when the extension's `complete` is false. A step's
  `metrics.cost_usd` stays `None`, because a price is computed per attempt, not per step.
- <a id="max-usd-no-price"></a>**`max_usd` with no price is refused at `plan`.**
  `resolve/contract.py::validate_budget_priced` refuses `run_limits.max_usd` when the model the launch
  pins (`Harness.effective_model`, ADR 0003#harness-names-effective-model) is not set or the card does
  not price it, on a harness that does not report its own cost and on a LiteLLM gateway route. A
  missing rate thus fails the plan, not the run.
- <a id="unenforceable-has-committed-half"></a>**An unenforceable `max_usd` crashes the attempt.**
  The monitor's `unenforceable` is true once a committed entry burned tokens that nothing priced,
  for the rest of the replicate, or while the open usage of a harness that reports no cost has no
  price. The runner kills an attempt at the first poll that reads it and ends it `CRASHED` with
  `AGENT_CONFIG_ERROR`, not a decoded kind, because a decoder can read the child's interrupt lines
  as a retryable crash. The monitor latches no `COST_BUDGET`. A harness that reports cost is exempt
  in flight, except on a LiteLLM gateway route.

## Alternatives rejected

- **A price rule per harness, or a pricing switch on `reports_cost`.** The record and the cap then
  price one attempt two ways.
- **A reported `0.0` as a free turn.** OpenCode and Pi report `0` for a model that their provider
  has no price for, so the record shows spend as nothing.
- **Latch `COST_BUDGET` on an unenforceable cap.** It records a cost-budget outcome for a run whose
  cost nobody knew.
- **Skip the replicate on an unenforceable cap.** A skip hides a run that ignored its cost cap.
- **A per-step `metrics.cost_usd` split from the attempt's price.** No step is priced on its own,
  so a split fabricates a measurement.
- **Clip a negative difference to `0`.** It hides a vendor change, and a `0` reads as a free prompt.
- **A flag for a reported cache write.** It can disagree with the list of buckets.

## Consequences

- A change to how the reducer folds or prices an attempt changes the record and the cap together;
  `tests/unit/kernel/test_monitor_budgets.py` prices one attempt both ways.
- A new price source joins `_SOURCE_STRENGTH` (arch#values-cost), which is asserted total over
  `CostSource` at import.
