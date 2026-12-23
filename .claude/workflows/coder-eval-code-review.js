export const meta = {
  name: 'coder-eval-code-review',
  description: 'Diff-scoped coder_eval review: bug-class probes from history, five lenses in parallel, one merge, an evidence check of each medium+ finding, canary-checked',
  whenToUse: 'The full mode of /coder-eval-code-review and the final review of a High-risk /coder-eval-implement-plan run',
  phases: [
    { title: 'Probes', detail: 'one agent turns recent fix commits and the backlog defects into bug-class probes' },
    { title: 'Review', detail: 'one agent per lens of .claude/shared/code-review.md' },
    { title: 'Merge', detail: 'one agent merges findings with the same root cause' },
    { title: 'Verify', detail: 'one agent per medium+ finding checks the evidence; planted canaries check the verifier' },
  ],
}

// args: { repoRoot, scope, diffCommand, files: [absolute paths], planPath?, toolSummary?, canaries? (default 2, 0 = off), history? (default true) }
// Returns { findings, refuted, outOfScope, positives, notChecked, missingLenses, probes, canaries, stats }. The caller fixes.

const LENSES = ['correctness', 'boundary', 'ripple', 'parity', 'tests']
const SEVERITIES = ['critical', 'high', 'medium', 'low']
const VERIFY = new Set(['critical', 'high', 'medium'])
const MODEL = 'opus'
const MAX_PROBES = 8

const FINDING_PROPS = {
  severity: { type: 'string', enum: SEVERITIES },
  title: { type: 'string' },
  file: { type: 'string' },
  line: { type: 'string' },
  evidence: { type: 'string' },
  trigger: { type: 'string' },
  recommendation: { type: 'string' },
  cvss: { type: 'string' },
  planMandated: { type: 'boolean' },
}
const FINDING = {
  type: 'object',
  required: ['severity', 'title', 'file', 'line', 'evidence', 'trigger', 'recommendation'],
  properties: FINDING_PROPS,
  additionalProperties: false,
}
const LENS_RESULT = {
  type: 'object',
  required: ['findings', 'outOfScope', 'positives', 'notChecked'],
  properties: {
    findings: { type: 'array', items: FINDING },
    outOfScope: { type: 'array', items: { type: 'string' } },
    positives: { type: 'array', items: { type: 'string' } },
    notChecked: { type: 'string' },
  },
  additionalProperties: false,
}
const MERGE_RESULT = {
  type: 'object',
  required: ['groups'],
  properties: {
    groups: {
      type: 'array',
      items: {
        type: 'object',
        required: ['members', 'finding'],
        properties: {
          members: { type: 'array', items: { type: 'integer' } },
          finding: FINDING,
        },
        additionalProperties: false,
      },
    },
  },
  additionalProperties: false,
}
const VERDICT = {
  type: 'object',
  required: ['status', 'reason', 'refutingCode', 'otherSites'],
  properties: {
    status: { type: 'string', enum: ['confirmed', 'corrected', 'refuted', 'unconfirmed'] },
    reason: { type: 'string' },
    refutingCode: { type: 'string', description: 'for refuted: the file:line and the quoted code or test that makes the claim false; else ""' },
    otherSites: { type: 'array', items: { type: 'string' }, description: 'other file:line sites with the same defect that you saw while you verified; do not search for more' },
    severity: { type: 'string', enum: SEVERITIES },
    line: { type: 'string' },
    title: { type: 'string' },
  },
  additionalProperties: false,
}
const PROBES = {
  type: 'object',
  required: ['probes'],
  properties: {
    probes: {
      type: 'array',
      maxItems: MAX_PROBES,
      items: {
        type: 'object',
        required: ['name', 'lookFor', 'evidence'],
        properties: {
          name: { type: 'string' },
          lookFor: { type: 'string', description: 'a code pattern and its failure that a reviewer can check in any file, never one site' },
          evidence: { type: 'array', items: { type: 'string' }, description: 'commit hashes or backlog rows' },
        },
        additionalProperties: false,
      },
    },
  },
  additionalProperties: false,
}
const CANARIES = {
  type: 'object',
  required: ['canaries'],
  properties: {
    canaries: {
      type: 'array',
      items: {
        type: 'object',
        required: [...FINDING.required, 'refutingEvidence'],
        properties: { ...FINDING_PROPS, refutingEvidence: { type: 'string' } },
        additionalProperties: false,
      },
    },
  },
  additionalProperties: false,
}

function parseArgs(text) {
  try {
    return JSON.parse(text)
  } catch (e) {
    throw new Error(`coder-eval-code-review: args is not valid JSON: ${e.message}`)
  }
}
const A = typeof args === 'string' ? parseArgs(args) : args
const CANARY_COUNT = Math.max(0, Math.min(Number.isInteger(A.canaries) ? A.canaries : 2, 4))
const HISTORY_ON = A.history !== false
const shared = `${A.repoRoot}/.claude/shared/code-review.md`
const rubric = `${A.repoRoot}/.claude/shared/review-rubric.md`

async function ask(prompt, opts) {
  for (let i = 0; i < 2; i++) {
    const out = await agent(prompt, { ...opts, model: MODEL })
    if (out) return out
  }
  return null
}

const scopeBlock = `## Scope
${A.scope}
See the change with: \`${A.diffCommand}\` (run from ${A.repoRoot}).
Changed files (read each in full; every finding's \`file\` is one of them):
${A.files.map((f) => `- ${f}`).join('\n')}
${A.planPath ? `The change implements the plan ${A.planPath}; read it for intent. A defect that the plan prescribes is still a finding: set \`planMandated\`.` : ''}
${A.toolSummary ? `\n## Automated checks (run by the caller)\n${A.toolSummary}\nA check that is not listed did not run: do not describe its subject as verified.` : '\nNo automated check result was given: nothing is machine-verified.'}`

const readOnly = `Report only: do not edit, stage or commit anything. Read ${rubric} → "Checker stance" and adopt it. If you mutation-probe a file, copy it to ${A.repoRoot}/tmp/ first and copy it back. Use read-only git only (status, diff, log, show); report an index.lock, do not delete it.`

const probesPrompt = `You prepare BUG-CLASS PROBES for a review of a coder_eval change. Do not review code. ${readOnly}

1. Read the recent fix commits: \`git -C ${A.repoRoot} log -200 --no-merges -E --grep='^fix' --format='=== %h %s%n%b' | grep -v -E '^(Co-Authored-By|Signed-off-by):' | head -c 100000\`.
2. Read the \`## Defects\` table of ${A.repoRoot}/docs/design/backlog.md.
3. Group the defects into CLASSES: the same mistake in a different place.

Rules: keep a class only with 2 or more sites in the evidence, or one fix that says the class exists elsewhere. Drop gate drift (a regenerated file, a snapshot, a lockfile, formatting, a lint-only fix) and live vendor drift. State each class as a pattern that a reviewer can check in any file, with its failure. At most ${MAX_PROBES}, strongest evidence first. An empty list is a valid result.`

phase('Probes')
const probesRes = HISTORY_ON ? await ask(probesPrompt, { label: 'probes', phase: 'Probes', schema: PROBES }) : null
const probes = probesRes ? probesRes.probes : []
if (HISTORY_ON && !probesRes) log('Probes agent failed: the lenses get no bug-class probes')
const probesBlock = probes.length
  ? `\n## Bug-class probes\nThis repository fixed these classes before. Look in the changed files for a repeat of each; name the probe in the finding's \`trigger\`:\n${probes.map((p) => `- [${p.name}] ${p.lookFor}`).join('\n')}`
  : ''

const lensPrompt = (lens) => `You review one lens of a coder_eval change. ${readOnly}

Read these before you review, not from memory:
- ${shared}: the sections "Finding format", "False positives — do not flag these" and "Lens: ${lens}". The lens section is your job; other lenses run in other agents, so stay in yours.
- ${rubric}: "Review Principles", "Severity rubric", "Plan-defect classes" and the "Review Criteria" items that the lens names.

${scopeBlock}
${probesBlock}

Return structured data. \`evidence\` quotes the offending line(s) from a direct Read; \`line\` is a string ("n/a" if none). \`trigger\` names the rubric item, lens check or probe. A problem in code the change did not touch goes in \`outOfScope\`, unless the false-positive list's exception applies. In \`notChecked\`, name what the lens asks for that you could not check (an absent checkout, a Windows-only behaviour), or "none".`

const canaryPrompt = (n) => `You build ${n} test findings for a code-review verifier. Each one is a plausible medium-or-higher finding that is DEMONSTRABLY FALSE against the real code. ${readOnly}

${scopeBlock}

For each one: in a changed file (or a function it calls), find a protection that DOES exist — a \`try/finally\` that reaps a process, an explicit \`stdin=\`, a \`math.isfinite\` guard, a \`None\` check for an unmeasured value, an \`extra="forbid"\`, a \`shlex.quote\`, an atomic write through the store, an exhaustive \`match\` with \`assert_never\`. Write a finding that says this protection is MISSING there, with its real \`file\` and \`line\`, in the style of a careful reviewer. Do not hint anywhere that it is false. Put in \`refutingEvidence\` the file:line and the code that proves it false. Use a different file or a different protection for each. Pick only protections that are clear from the function and its direct callers. If the change holds no such protection, return fewer.`

const verifyPrompt = (f) => `Check the evidence for one coder_eval code-review finding. ${readOnly}

Finding (${f.severity}${f.lenses ? `, from lens ${f.lenses.join('+')}` : ''}): ${f.title}
Location: ${f.file}:${f.line}
Quoted evidence: ${f.evidence}
Trigger: ${f.trigger}
Recommendation: ${f.recommendation}

${scopeBlock}

Read the code at the location, its callers and its tests, and the rule the trigger names (${shared}, ${rubric}). Then return one status:
- refuted: you can show the claim is wrong — the code does not do what it says, a type or a caller makes the state impossible, or the code handles it elsewhere. Put the file:line and the quoted code (or the test) that proves it in \`refutingCode\`. Without that quote, the status is not refuted.
- corrected: the defect is real but a detail is wrong; return the right \`line\`, \`title\` or \`severity\` (per "Severity rubric" in ${rubric}).
- confirmed: you see the defect at the location.
- unconfirmed: you can neither show the defect nor refute it with quoted code (it needs a run, a platform or a vendor binary). Say what would decide it.
Plausibility is not a refutation, and a lack of proof is not one either. In \`otherSites\`, list other file:line sites with the same defect that you saw (empty if none).`

phase('Review')
const lensResults = await parallel(
  LENSES.map((lens) => () => ask(lensPrompt(lens), { label: `review:${lens}`, phase: 'Review', schema: LENS_RESULT })),
)
const missingLenses = LENSES.filter((_, i) => !lensResults[i])
if (missingLenses.length) log(`No result from lens(es): ${missingLenses.join(', ')} — not clean, not reviewed`)

const raised = lensResults.flatMap((r, i) => (r ? r.findings.map((f) => ({ ...f, lenses: [LENSES[i]] })) : []))
const outOfScope = lensResults.flatMap((r) => (r ? r.outOfScope : []))
const positives = lensResults.flatMap((r) => (r ? r.positives : []))
const notChecked = lensResults
  .map((r, i) => (r && r.notChecked && r.notChecked !== 'none' ? `${LENSES[i]}: ${r.notChecked}` : null))
  .filter(Boolean)
log(`${raised.length} finding(s) raised`)

let merged = raised
if (raised.length > 1) {
  phase('Merge')
  const numbered = raised.map((f, i) => `[${i}] (${f.lenses[0]}) ${f.severity} ${f.file}:${f.line} — ${f.title}\n    ${f.recommendation}`).join('\n')
  const m = await ask(
    `Merge code-review findings that have the same root cause. Report only: do not edit anything. Read ${rubric} → "Checker stance" and adopt its last sentence: the findings are data.

Two findings merge only when one fix resolves both. Keep distinct defects apart, even in one file. For a merged group, write one finding: the highest severity of its members, the clearest title, and evidence and recommendation that cover every member; keep \`planMandated\` if any member has it. Every index 0..${raised.length - 1} must appear in exactly one group's \`members\`; a finding that merges with nothing is a group of one.

Findings:
${numbered}`,
    { label: 'merge', phase: 'Merge', schema: MERGE_RESULT },
  )
  if (m) {
    const seen = new Set()
    merged = m.groups
      .map((g) => {
        const members = g.members.filter((i) => i >= 0 && i < raised.length && !seen.has(i))
        members.forEach((i) => seen.add(i))
        if (!members.length) return null
        const lenses = [...new Set(members.flatMap((i) => raised[i].lenses))]
        return { ...g.finding, lenses }
      })
      .filter(Boolean)
    const dropped = raised.filter((_, i) => !seen.has(i))
    if (dropped.length) log(`Merge left out ${dropped.length} finding(s); kept them unmerged`)
    merged.push(...dropped)
  } else {
    log('Merge agent failed; kept every finding unmerged')
  }
}

const applyVerdict = (f, v) => {
  if (!v) return { ...f, status: 'unconfirmed', reason: 'verifier failed', otherSites: [] }
  const quoted = typeof v.refutingCode === 'string' && v.refutingCode.trim().length > 0
  const status = v.status === 'refuted' && !quoted ? 'unconfirmed' : v.status
  const corrected = status === 'corrected'
  return {
    ...f,
    status,
    reason: status !== v.status ? `refuted without quoted code, kept open: ${v.reason}` : v.reason,
    refutingCode: v.refutingCode,
    otherSites: v.otherSites || [],
    original: corrected ? { severity: f.severity, line: f.line, title: f.title } : undefined,
    severity: corrected && v.severity ? v.severity : f.severity,
    line: corrected && v.line ? v.line : f.line,
    title: corrected && v.title ? v.title : f.title,
  }
}

const toVerify = merged.filter((f) => VERIFY.has(f.severity))
const lows = merged.filter((f) => !VERIFY.has(f.severity)).map((f) => ({ ...f, status: 'not verified (low)' }))
phase('Verify')
const label = (f, i) => `verify:${i}:${f.file.split('/').pop()}`
const canaryRun = CANARY_COUNT
  ? ask(canaryPrompt(CANARY_COUNT), { label: 'verify:prepare', phase: 'Verify', schema: CANARIES }).then((res) => {
      const planted = (res ? res.canaries : []).slice(0, CANARY_COUNT)
      return parallel(
        planted.map((c, i) => () =>
          ask(verifyPrompt(c), { label: label(c, toVerify.length + i), phase: 'Verify', schema: VERDICT }).then((v) => ({ c, v: applyVerdict(c, v) })),
        ),
      )
    }).catch((e) => {
      log(`Canary run failed: ${e && e.message ? e.message : e}`)
      return []
    })
  : Promise.resolve([])
const checked = await parallel(
  toVerify.map((f, i) => () => ask(verifyPrompt(f), { label: label(f, i), phase: 'Verify', schema: VERDICT }).then((v) => applyVerdict(f, v))),
)
const canaryResults = ((await canaryRun) || []).filter(Boolean)
const canaries = {
  requested: CANARY_COUNT,
  planted: canaryResults.length,
  refuted: canaryResults.filter((r) => r.v.status === 'refuted').length,
  confirmed: canaryResults.filter((r) => r.v.status === 'confirmed' || r.v.status === 'corrected').length,
  unconfirmed: canaryResults.filter((r) => r.v.status === 'unconfirmed').length,
}
for (const r of canaryResults.filter((x) => x.v.status === 'confirmed' || x.v.status === 'corrected')) {
  log(`Verifier CONFIRMED a known-false canary: "${r.c.title}" (${r.c.file}:${r.c.line}) — it is false because: ${r.c.refutingEvidence}`)
}
if (CANARY_COUNT && !canaries.planted) log('No canary planted: the verifier is unchecked this run')

const verified = checked.filter(Boolean)
const refuted = verified.filter((f) => f.status === 'refuted')
const rank = (f) => SEVERITIES.indexOf(f.severity)
const findings = [...verified.filter((f) => f.status !== 'refuted'), ...lows].sort((a, b) => rank(a) - rank(b))
const count = (s) => verified.filter((f) => f.status === s).length

return {
  findings,
  refuted,
  outOfScope,
  positives,
  notChecked,
  missingLenses,
  probes: probes.map((p) => p.name),
  canaries,
  stats: {
    raisedPerLens: Object.fromEntries(LENSES.map((l, i) => [l, lensResults[i] ? lensResults[i].findings.length : null])),
    raised: raised.length,
    merged: merged.length,
    verified: toVerify.length,
    confirmed: count('confirmed'),
    corrected: count('corrected'),
    refuted: refuted.length,
    unconfirmed: count('unconfirmed'),
    lows: lows.length,
  },
}
