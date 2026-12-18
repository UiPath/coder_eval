# 0001. The decision records and the docs

## Context

coder-eval keeps three kinds of design text: the ADRs under `docs/adr/`,
`docs/design/architecture.md` and `docs/design/backlog.md`. A reader who follows a pointer must find
the rule that holds, once, in one place. The user docs under `docs/` are served at
`coder-eval.com/docs`, so a page path, a nav entry and a heading slug are public URLs.

## Decision

- <a id="adr-written-only-decision"></a>**An ADR is written only for a decision with real
  alternatives.** A choice that the code and its names explain gets no ADR. A decision stays only
  when a competent edit would break it and the code cannot say the reason.
- <a id="adr-states-decision-holds"></a>**An ADR states the decision that holds, in present tense,
  and stays short.** A change edits the text in place; git keeps the earlier text. A decision is the
  rule and at most two sentences of reason, and an ADR stays under about 1,000 words. Review holds
  the size.
- <a id="new-decision-goes-topic"></a>**A new decision goes into the topic ADR that owns it.** A new
  ADR is written only for a new topic. A file name never changes, because links use it.
- <a id="citation-rule-names-adr"></a>**A citation of a rule names the ADR and the decision's
  anchor.** A decision is `ADR NNNN#slug`; an architecture section, rule or item is `arch#<slug>`. A
  deleted decision takes its anchor with it, and no other decision moves.
  `tools/generate/adrs.py::dangling_citations` fails a tracked line whose citation has no target,
  cites a decision or section by its number, or links text to a different anchor; it does not read
  `CHANGELOG.md`, `fixtures/`, `c/` or `*.jsonl`.
- <a id="each-kind-text-has"></a>**Each kind of text has one home.** An ADR holds a decision and its
  reason; a measured result is one sentence with its value. `architecture.md` holds the shape, and a
  decided value is a row of its Appendix D. A review finding that no check guards is a row of
  `docs/design/backlog.md`.
- <a id="decision-cited-only-where"></a>**Shipped code cites a decision only where a wrong edit is
  likely.** The citation is one `Rationale:` line in the module docstring, or a `# noqa` that names
  its reason and an ADR (R11). A `Rationale:` line meets the bar: the obvious edit breaks a decision
  about security, credentials, the process lifecycle, retry, a verdict or a record, and the code
  cannot say why. A user-visible message names no ADR.
- <a id="docstring-states-contract"></a>**A docstring states the contract; a comment records what
  the code cannot say.** A docstring says what a caller must know, not how the code came to be. A
  comment that restates the code is deleted.
- <a id="user-docs-keep-their"></a>**The user docs keep their public links and speak the user's
  vocabulary.** `mkdocs.yml` sets the toc `slugify` to `pymdownx.slugs.slugify(case="lower")`, the
  slugs of the live site. A published anchor that loses its heading keeps an explicit `<a
  id="old-anchor"></a>`. User text names no ADR, plan, architecture section or internal class.
- <a id="prose-holds-no-calendar"></a>**Prose holds no calendar date and no history.** Comments,
  docstrings, messages and every doc state what the system does now. A present-tense fact about
  0.12.7 that a user, `migrate` or the Evalboard bridge needs is allowed, and a data date (a record
  timestamp, a run id, a dated model id) is not prose.

## Alternatives rejected

- **Immutable ADRs with amendments.** A reader who follows a pointer can read a rule that no longer
  holds. Git keeps the history.
- **One ADR per decision.** The rules of one topic spread over many files.
- **A citation by decision or section number.** Deleting a decision renumbers the ones after it.
- **A check of prose.** A word budget or a date scan needs exemptions and judgement.

## Consequences

- An edit that deletes a decision edits only the lines that cite it, and `dangling_citations` names
  each of them.
- Review holds the prose norms, the size, the citation bar and a heading rename in a user doc.
