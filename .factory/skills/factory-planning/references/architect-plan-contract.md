# Architect Candidate Plan Contract

Use the [canonical template](plan-content.md) and its exact metadata keys.
The [plan contract](plan-contract.md) governs promotion by the coordinator.

## Plan ownership

Define scope and exclusions, observable capabilities, flow and exceptions,
solution shape, owners, contracts, decisions, evidence, unknowns, risks,
readiness, acceptance, QA and handoff. Keep durable meaning across refactors.
Leave task and slice IDs, estimates, dependencies and publication metadata
to Decompose. Current paths, private symbols, edit order and commands belong
to Implement unless essential to architecture or compatibility. Avoid
implementation inventory for planning-only requests.

## Candidate state and previous revision

- First presentation uses revision 1. Drafts use `PLAN_READY`, `draft`,
  `approved_revision: none`. No question budgets, counters or task counts.
- After presentation a semantic change increments the revision once and
  resets approval. This includes changes to scope, outcome, behavior,
  solution shape, decisions, contract, boundaries, readiness, verification,
  source conclusions or handoff. Spelling, formatting and machine-only
  repairs preserve draft revision and approval state.
- Approved bytes are immutable. Only an explicitly authorized requirements
  change starts a new draft from approval. The coordinator preserves previous
  approved bytes and approval evidence in an immutable Git commit.
- Compare the new candidate with its predecessor. Preserve stable CAP, AC
  and decision IDs and meaning outside the authorized delta, including
  negative, no-op and failure paths. Report conflicting requirements outside
  scope instead of resolving them in the draft.

Validate every subsequent candidate against the unchanged live target with
`--previous`. For a nonsemantic change also pass
`--change-kind nonsemantic --change-evidence "{specific rationale}"`
using the coordinator's evidence. If classification or required evidence is missing,
return to the coordinator. Check meaning independently.

Under `Source and context`, record delegation verbatim as a plain list item:

```markdown
- Planning authorization: explicit_user_delegation — "{exact directive}"
```

Otherwise use the template's awaiting-approval wording. Never fabricate
external facts, weaken protection or infer continuation authority from a
recommendation. Approval-only transitions belong to the coordinator.
