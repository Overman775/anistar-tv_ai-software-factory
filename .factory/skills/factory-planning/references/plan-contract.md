# Factory Planning Plan Contract

Review the candidate for `docs/plans/{plan_id}.md` against authorized
requirements. No fixed word-count target applies.

## Ownership

Plan content is the durable semantic layer. Record the goal, scope,
non-goals, stable capabilities/requirements (`CAP-{NN}`), observable behavior
and exceptions, solution, ownership, contracts, decisions, risks, readiness,
QA intent and handoff advice.

Planning does not own task/slice IDs, purpose, boundaries, affected
layers, estimates, ticket dependency graph, deferred work or publication ID.
Decompose derives these. Never use future task/slice IDs in plan structure
or applicability. Implement owns current paths, symbols, edit order and
commands. A plan-only request stops without current
implementation-detail lookup.

## Metadata and State

Use exactly these metadata keys:

```text
plan_id: stable-kebab-case-id
revision: 1
plan_state: PLAN_READY
status: draft | approved
approved_revision: none | N
source: request | spec | local | mixed
handoff_recommendation: direct | decompose | either
```

No question budgets, counters, publication metadata, task counts, or estimates.

Only a complete preflight-clean plan becomes a reviewable revision.
Both states require `PLAN_READY`. A draft has `approved_revision: none`.
For `status: approved`, require `approved_revision == revision` and one of:

- exact approval of the presented revision `N`,
- explicit delegated planning captured before discovery, allowing approval
  without another owner checkpoint.

For delegation, record and quote the two entries together. Name the
source and preserve the exact directive. Keep metadata unchanged.

```markdown
- Source and context: {source}
- Planning authorization: explicit_user_delegation — "{exact directive}"
```

Start at revision `1`. Before first presentation, discovery and draft repairs
consume no revision. After promotion a semantic change increments once and
resets approval. Include behavior, scope, outcome, solution, decisions, contracts,
boundaries, readiness, checks, source conclusions and handoff advice.

The coordinator classifies changes. Formatting, spelling, URL normalization
and machine repairs preserving meaning keep draft revision and approval state.
For a confirmed nonsemantic edit give `--change-kind nonsemantic --change-evidence`
with a specific rationale. Verify meaning independently. The validator still
checks IDs, metadata and approval-only byte invariants.

Approved bytes stay immutable in Git history. Keep one canonical
`docs/plans/{plan_id}.md`; do not create revision-specific plan files. Only explicit
user-authorized requirements changes start next draft revision in staging. After
approval, parent may replace canonical path only when previous approved bytes and
approval evidence are preserved in an immutable Git commit. Record prior/new
commits in session when available; never rewrite approved history. Existing runs
keep pinned bytes/revision/hash and require authorized re-intake for any drift.
Implement and Decompose cannot revise approved requirements to fit implementation.

Use the [shared plan content and canonical template](plan-content.md).

## Working Session and Questions

Keep questions, `USER_DECISION`, `BLOCK`, contradictions and answer history
in the [working session](session-contract.md). Require its exit criteria
before promoting a draft.

## Transactional Persistence and Approval

1. Check each complete private draft or approval candidate. Record semantic
   preflight, then deterministic validation. After promotion use `--previous`
   for each transition. Return gaps to discovery. For a machine-only error
   allow one repair and rerun both checks.
2. Record the checked draft using the packet's `PLAN_READY` return. The
   transaction preserves exact bytes, hash, revision and Architect handle.
   Use that hash as `--basis` for independent `planning run review`. Give
   the coordinator's `--actor` and `--evidence`. Send `--outcome needs_work`
   back to Architect. For `--outcome approved` supply `--reference` and `--file`.
3. Only an approved plan can replace the public file. Use `prepare-publication`
   then `publish` for atomic installation of the prepared sibling. Preserve
   the last valid target and checkpoint on failure or interruption.

On cancellation stop and report retained session and plan paths. Never
discard them. Require `Confirm revision N` or prior explicit delegation.
Delegation gives advance authorization, not exact revision review.
Discovery answers grant no approval. Keep the revision number. On either
route the approval candidate must differ only in approval metadata
from the validated draft.

`handoff_recommendation` advises. After approval the owner may select
`factory-implement` even for `decompose` (flag size and risk), or
`factory-decompose`. Only the parent may continue automatically when
delegated planning accompanied an explicit request for that next step.
Planning never launches downstream.

Both downstream paths may apply the shared implementation-detail contract
without new semantic approval. Decompose adds relevant anchors to task
Markdown. Implement records current anchors in `execution-brief.md`.
Placement changes cannot change approved behavior.

## Execution sketch boundary

The parent may attach a separate non-authorizing agent workflow sidecar under
staging, bound to this plan revision/hash. It is not a new semantic plan section
or a ticket dependency DAG. Its assignments can change inside approved outcome
and check constraints; semantic changes still require a new approved revision.
