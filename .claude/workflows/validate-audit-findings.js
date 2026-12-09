export const meta = {
  name: 'validate-audit-findings',
  description: 'Re-verify security-audit findings against repo source with adversarial refuters',
  whenToUse: 'An audit run produced findings.json / FINDINGS-DETAIL.md / REPORT.md and you must confirm or knock down each record before acting on it. Pass {runDir, repo, severity} or explicit fingerprints.',
  phases: [
    { title: 'Scope', detail: 'pull candidate records out of the audit run' },
    { title: 'Re-verify', detail: 'one agent per finding re-checks every cited file:line against the working tree' },
    { title: 'Refute', detail: 'two skeptics per load-bearing claim try to break it' },
    { title: 'Verdict', detail: 'per-finding verdict, corrections and fix guidance' },
  ],
}

// ---------------------------------------------------------------- args

const RUN = (args && args.runDir) || '/Users/ankit/security-audit-skill/tesserak/run-1'
const REPO = (args && args.repo) || '/Users/ankit/TW/tesserak'
const SEVERITY = (args && args.severity) || 'high'
const VERDICT_WANTED = (args && args.verdictWanted) || 'confirmed'
const WANTED = (args && args.fingerprints) || null
const MAX_CLAIMS = (args && args.maxLoadBearing) || 2
const LIMIT = (args && args.limit) || 12

const READONLY =
  'STRICTLY READ-ONLY: do not create, edit, move or delete any file, and do not run any command ' +
  'that writes. Report findings only. Never paste secrets or .env values into your output.'

// -------------------------------------------------------------- schemas

const CANDIDATES_SCHEMA = {
  type: 'object',
  properties: {
    findings: {
      type: 'array',
      items: {
        type: 'object',
        properties: {
          fingerprint: { type: 'string' },
          title: { type: 'string' },
          severity: { type: 'string' },
          entrypoint: { type: 'string' },
          detailSection: { type: 'string', description: 'Heading in FINDINGS-DETAIL.md, e.g. "D.2"' },
        },
        required: ['fingerprint', 'title', 'severity'],
      },
    },
    totalMatched: { type: 'integer' },
    notes: { type: 'string' },
  },
  required: ['findings', 'totalMatched'],
}

const VERIFY_SCHEMA = {
  type: 'object',
  properties: {
    fingerprint: { type: 'string' },
    claims: {
      type: 'array',
      items: {
        type: 'object',
        properties: {
          index: { type: 'integer' },
          claim: { type: 'string', description: 'The report claim, quoted or closely paraphrased' },
          citedAs: { type: 'string', description: 'The file:line the report cites as evidence' },
          actual: { type: 'string', description: 'What is actually at that file:line' },
          holds: { type: 'boolean' },
          loadBearing: {
            type: 'boolean',
            description: 'true if the vulnerability would not exist without this claim',
          },
          correction: { type: 'string', description: 'Empty when holds is true' },
        },
        required: ['index', 'claim', 'holds', 'loadBearing'],
      },
    },
    overall: {
      type: 'string',
      enum: ['confirmed', 'confirmed_with_corrections', 'partially_confirmed', 'not_reproducible', 'already_fixed'],
    },
    notes: { type: 'string' },
  },
  required: ['fingerprint', 'claims', 'overall', 'notes'],
}

const REFUTE_SCHEMA = {
  type: 'object',
  properties: {
    index: { type: 'integer' },
    refuted: { type: 'boolean' },
    lens: { type: 'string' },
    reasoning: { type: 'string' },
    evidence: { type: 'string', description: 'file:line or command output that settles it' },
  },
  required: ['index', 'refuted', 'lens', 'reasoning'],
}

const VERDICT_SCHEMA = {
  type: 'object',
  properties: {
    fingerprint: { type: 'string' },
    title: { type: 'string' },
    severitySustained: { type: 'string', description: 'high/medium/low after refutation, or the original if unchanged' },
    verdict: {
      type: 'string',
      enum: ['confirmed', 'confirmed_with_corrections', 'partially_confirmed', 'not_reproducible', 'already_fixed'],
    },
    whatHolds: { type: 'array', items: { type: 'string' } },
    whatDoesNot: { type: 'array', items: { type: 'string' } },
    reportErrors: { type: 'array', items: { type: 'string' }, description: 'Places the report is simply wrong' },
    fixRecommendation: { type: 'string' },
    residualRisk: { type: 'string', description: 'What the fix does NOT close' },
    testGuidance: { type: 'string' },
  },
  required: ['fingerprint', 'verdict', 'whatHolds', 'whatDoesNot', 'fixRecommendation', 'residualRisk'],
}

// ---------------------------------------------------------- tag helper

const tag = (fp) => {
  const s = String(fp || 'finding')
    .replace(/[^A-Za-z0-9._-]+/g, '-')
    .replace(/-+/g, '-')
    .slice(-48)
  return s || 'finding'
}

// -------------------------------------------------------------- Scope

phase('Scope')

let targets
if (WANTED && WANTED.length) {
  targets = WANTED.map((f) => ({ fingerprint: f, title: '', severity: SEVERITY, detailSection: '' }))
  log(`Scope skipped — ${targets.length} fingerprint(s) supplied via args.fingerprints`)
} else {
  const scoped = await agent(
    `A security audit run lives at ${RUN}. I need the list of its findings at severity "${SEVERITY}" ` +
      `with verdict "${VERDICT_WANTED}".

IMPORTANT: ${RUN}/findings.json is very large (hundreds of KB) and ${RUN}/REPORT.md is larger still.
Do NOT read either file whole — it will overflow your context. Extract with a script instead, for example:

  python3 -c "
import json
d = json.load(open('${RUN}/findings.json'))
for f in d:
    sev = (f.get('severity') or {}).get('overall_severity')
    if sev == '${SEVERITY}' and f.get('verdict') == '${VERDICT_WANTED}':
        print(f['fingerprint'], '|', f['title'][:110])
"

Adjust to the actual record shape once you have seen one record's keys (print json.dumps(d[0], indent=1)[:2000] to inspect — a slice, not the whole file).

Then, for each matching record, find its section in ${RUN}/FINDINGS-DETAIL.md with:
  grep -n "^## D\\." ${RUN}/FINDINGS-DETAIL.md
and note which "D.<n>" heading each fingerprint falls under.

Return every matching record. ${READONLY}`,
    { label: 'scope:candidates', phase: 'Scope', effort: 'low', schema: CANDIDATES_SCHEMA },
  )
  if (!scoped || !scoped.findings || !scoped.findings.length) {
    log(`Scope found no ${VERDICT_WANTED} findings at severity "${SEVERITY}" in ${RUN} — nothing to validate`)
    return []
  }
  targets = scoped.findings.slice(0, LIMIT)
  if (scoped.findings.length > targets.length) {
    log(
      `Scope TRUNCATED: ${scoped.findings.length} records matched "${SEVERITY}", validating the first ` +
        `${targets.length}. Raise args.limit to cover the rest — the remainder are NOT validated.`,
    )
  } else {
    log(`Scope: ${targets.length} ${SEVERITY} record(s) at verdict "${VERDICT_WANTED}"`)
  }
}

// --------------------------------------------- Re-verify → Refute → Verdict

const results = await pipeline(
  targets,

  // Stage 1 — independent re-verification of every cited claim.
  (t) =>
    agent(
      `You are re-verifying ONE security-audit finding against the actual source tree. Be a skeptic: the
report was written by another process and may be wrong about line numbers, may overstate a consequence,
and may propose a fix that does not do what it claims.

  Repo under test : ${REPO}
  Audit run       : ${RUN}
  Fingerprint     : ${t.fingerprint}
  Title           : ${t.title}

Steps:
1. Read the finding's full detail. In ${RUN}/FINDINGS-DETAIL.md run
     grep -n "${String(t.fingerprint).replace(/"/g, '')}" ${RUN}/FINDINGS-DETAIL.md
   then read that section (the "Ordered trace", "Evidence", "Conditions and containment" and
   "Source-level remediation" blocks). Use offsets/limits — the file is large. Do not read it whole.
2. For EVERY claim in the "Evidence" list and every step of the "Ordered trace" table, open the cited
   file at the cited line in ${REPO} and check it says what the report says. Record the actual content.
3. Separately check the report's REASONING, not just its quotations:
   - Is the cited code actually reachable from the stated entrypoint?
   - Does an upstream check already neutralise the claim? (grep for other guards on the same path)
   - Would the claimed consequence actually follow, or does something downstream bound it?
   - Does the proposed "Source-level remediation" actually close the hole, or is part of it redundant?
4. Mark each claim loadBearing only if removing it would make the vulnerability disappear.

Return one entry per claim you checked, with index 0,1,2,... in the order you checked them.
${READONLY}`,
      { label: `verify:${tag(t.fingerprint)}`, phase: 'Re-verify', schema: VERIFY_SCHEMA },
    ),

  // Stage 2 — adversarial refutation of the load-bearing claims that survived stage 1.
  (v, t) => {
    if (!v) return null
    const live = (v.claims || []).filter((c) => c.holds && c.loadBearing).slice(0, MAX_CLAIMS)
    if (!live.length) {
      log(`${tag(t.fingerprint)}: no load-bearing claims survived re-verification — skipping refuters`)
      return { t, v, refutations: [] }
    }
    return parallel(
      live.map((c) => () =>
        parallel([
          // Lens A — is the quotation honest?
          () =>
            agent(
              `LENS: QUOTATION. Try to REFUTE this claim from a security-audit report by checking whether
the report quoted the source honestly.

  Repo: ${REPO}
  Fingerprint: ${t.fingerprint}
  Claim (index ${c.index}): ${c.claim}
  Cited as: ${c.citedAs || '(no citation given)'}

Open the cited file and line in ${REPO}. Refute if:
  - the line does not contain what the report says it contains;
  - the line number is off, or points at different code;
  - the report quotes a real line but elides a guard, an early return or a validation on the same path;
  - the report describes the code's behaviour differently from what the code does.

Set refuted=true if the quotation is inaccurate or materially misleading. When the code genuinely says
what the report says, set refuted=false. Default to refuted=false only on clear positive evidence —
if you cannot open and read the code, set refuted=true and say why.

Return index=${c.index} and lens="quotation". ${READONLY}`,
              { label: `refute-quote:${tag(t.fingerprint)}#${c.index}`, phase: 'Refute', schema: REFUTE_SCHEMA },
            ),
          // Lens B — does the consequence follow?
          () =>
            agent(
              `LENS: CONSEQUENCE. Try to REFUTE this claim from a security-audit report by checking whether
the claimed IMPACT actually follows, even if the quoted code is accurate.

  Repo: ${REPO}
  Fingerprint: ${t.fingerprint}
  Claim (index ${c.index}): ${c.claim}

Assume for this exercise that the quoted code is exactly as reported. Then attack the reasoning:
  - Is the sink reachable from the stated entrypoint, or does routing/middleware/dependency wiring block it?
  - Does another control upstream (a scope check, a validator, a constraint, a fail-closed default)
    already prevent the outcome? Grep the repo for it rather than assuming.
  - Does something downstream bound the effect (an exception, a retry, a quota, a prefix check, a
    single-tenant constraint) enough that the stated severity is not supported?
  - Is the attacker precondition the report states actually achievable in a default deployment?
  - Would the report's own proposed remediation be a no-op for this claim?

Set refuted=true if the consequence does not follow or is materially overstated. Cite the file:line that
settles it. Return index=${c.index} and lens="consequence". ${READONLY}`,
              { label: `refute-impact:${tag(t.fingerprint)}#${c.index}`, phase: 'Refute', schema: REFUTE_SCHEMA },
            ),
        ]).then((pair) => pair.filter(Boolean)),
      ),
    ).then((groups) => ({ t, v, refutations: groups.filter(Boolean).flat() }))
  },

  // Stage 3 — fold it all into a verdict.
  (r, t) => {
    if (!r) return null
    const { t: ft, v, refutations } = r
    const killed = (refutations || []).filter((x) => x.refuted)
    log(`${tag(ft.fingerprint)}: verdict ${v.overall} — ${(refutations || []).length} refutation vote(s), ${killed.length} succeeded`)
    return agent(
      `Produce the final validation verdict for ONE security-audit finding.

  Repo: ${REPO}
  Fingerprint: ${ft.fingerprint}
  Title: ${ft.title}

Independent re-verification result (JSON):
${JSON.stringify(v, null, 1)}

Adversarial refutation votes (JSON):
${JSON.stringify(refutations || [], null, 1)}

Rules for the verdict:
- A claim that ANY refuter knocked down does NOT count as holding, even if the verifier accepted it.
  Say so explicitly in whatDoesNot.
- "confirmed_with_corrections" = the vulnerability is real but the report misstates something material
  (a line, a scope, a consequence, or the part of its own proposed fix that actually does the work).
- "not_reproducible" = the central claim does not survive. "already_fixed" = the current tree does not
  contain the defect.
- fixRecommendation must describe the MINIMAL change that closes the hole, name the real control versus
  anything that is only defence in depth, and call out any behaviour change the fix introduces.
- residualRisk must state plainly what the fix leaves open. Do not leave this empty.
- testGuidance must name a regression test that FAILS on the current tree and passes after the fix, and
  must use helpers that actually exist in the repo.

Return verdict, whatHolds, whatDoesNot, reportErrors, fixRecommendation, residualRisk, testGuidance,
severitySustained. ${READONLY}`,
      { label: `verdict:${tag(ft.fingerprint)}`, phase: 'Verdict', schema: VERDICT_SCHEMA },
    )
  },
)

const clean = results.filter(Boolean)
log(
  `Done: ${clean.length}/${targets.length} finding(s) validated` +
    (clean.length < targets.length ? ` — ${targets.length - clean.length} dropped (agent error or skipped)` : ''),
)
return clean