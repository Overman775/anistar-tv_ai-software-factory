# Plan content and template

## Reality Check Taxonomy

Keep `INFO | ASK | BLOCK`, pending `USER_DECISION` and provenance in the
session. Resolve contradictions and required blockers before presentation.
Distinguish `official_fact` (authoritative source and version),
`user_acceptance_observation`, `project_fact` and `inference`. Label assumptions.
Delegation can settle app-owned choices within scope. Never invent external
contracts or consent, waive security or infer execution authority.

## Human-first Rules

Use the assigned artifact language. State names like `loading/error/retry/empty`
are ordinary prose unless they are exact identifiers. Check rendered wording
once, do not count language ratios. Do not optimize for a fixed word count.

### Section-role deduplication map

- Explain the feature in the first three sections. Give each capability a
  stable execution seed with outcome, owner, contract, states and acceptance.
  Use one numbered primary flow and an exception/decision table for branches.
  Describe responsibilities and placement first.
  Current code anchors may appear as evidence-backed references only for
  architecture or compatibility.
- Put the single full statement and rationale of a settled material choice
  in `D-{NN}`. Elsewhere reference the ID. Deduplicate semantically.
  Repeat a short guard only for clarity.
- Keep verified facts under solution or evidence. Split out any unresolved
  external part as `EXT-{NN}` with owner and explicit non-empty `handling:`.
  Keep exclusions, research and risks in their own fields.
- Separate deterministic developer outcomes from device and integration QA.
  Add the readiness matrix when an external dependency
  prevents implementation of named capabilities.
  Items affecting only QA/release do not require the matrix. State their
  boundary. Do not add readiness tables by quota.

Pseudocode is optional. Include only to clarify a state machine, reducer, schema, or
algorithm, using natural-language lines in the shown `text` fence, no
production code.

## API Evidence

Every declared capability must be covered by at least one typed row
in the contract table. Use `global` or a
comma-separated list of declared `CAP-*` IDs. Share rows where applicable.
Choose `backend_api`, `platform_plugin_api`, `storage`, `local_contract`,
`external_contract` (other provider rules) or evidenced `none`. Show only
details affecting behavior. Keep the full API/platform fingerprint internal.

## Canonical Template

````markdown
# Plan: {short title}
plan_id: {stable-kebab-case-id}
revision: {N}
plan_state: PLAN_READY
status: draft | approved
approved_revision: {none | N}
source: request | spec | local | mixed
handoff_recommendation: direct | decompose | either

## What changes
- Problem/goal:
- Observable outcome:
- In scope:
  - CAP-01 — {complete capability or requirement}.
- Out of scope:
- Source and context:
- Planning authorization: {awaiting revision approval | explicit_user_delegation — "exact user wording"}.

## How it works
### Main flow
1. {Action/user or system state}.
2. {Next observable behavior}.

### Exceptions and branches
| Condition | Behavior | Related decision |
| :--- | :--- | :--- |
| ... | ... | D-01 |

### Behavior pseudocode
```text
Optional natural-language lines only when clearer than prose.
```

## Solution structure
| Area/owner | Responsibility and change | Why | Decision |
| :--- | :--- | :--- | :--- |
| ... | ... | ... | D-01 |

### Contract and evidence
| Applicability | Contract type | Behaviorally significant details | Evidence |
| :--- | :--- | :--- | :--- |
| CAP-01 | local_contract | ... | `project_fact`: ... |

## Key decisions
| ID | Decision | Why | Applicability | Verification/constraint |
| :--- | :--- | :--- | :--- | :--- |
| D-01 | ... | ... | CAP-01 | ... |

`Applicability`: comma-separated declared `CAP-{NN}` or
`global`, but not future task IDs. Facts and external dependencies do not become
decision rows.

If there are no significant decisions, replace the table with:

```markdown
- No significant decisions.
```

In that case use `—` in the preceding `Related decision` and
`Decision` cells. Each referenced `D-*` must have one declared decision row.

## Unknowns and boundaries
- External dependencies and handling:
  - EXT-01 — {external owner and missing fact}; handling: {what, who verifies it and when}.
- Research, timebox and outcome:
- Risks:

## Readiness and verification
### Acceptance criteria
| ID | Applicability | Criterion | Verification |
| --- | --- | --- | --- |
| AC-01 | CAP-01 | {Observable mandatory outcome} | {How to verify the outcome} |

### Developer acceptance and readiness
- Acceptance:
- Readiness:

{Optional, when external dependencies delay implementation:}

| Capability | Current readiness | Start condition |
| :--- | :--- | :--- |
| CAP-01 | Partially ready | Contract EXT-01 published |

### QA checks
- {Observable user/integration check}.

## Handoff
- Recommendation: `direct | decompose | either`.
- Why:
- What the next stage receives:
- Warning/conditions:
- Continuation: {awaiting user choice | pre-authorized direct execution | pre-authorized decomposition | plan only}.
- Recommendation alone does not authorize continuation.
````

Keep all seven H2 sections in order. Remove instructions and unused options.
Pre-authorized continuation requires both `explicit_user_delegation` and
the original request for that step. Otherwise use `awaiting user choice`
or `plan only`. Never launch downstream work here.

## Stable acceptance criteria

Follow [verification rules](../../../gates/common/verification-rules.md).
Check each promised behavior against its source and criterion, including
negative cases. Preserve AC IDs across revisions. Project gates and extra
diagnostics supplement acceptance. New tests alone cannot change behavior.
