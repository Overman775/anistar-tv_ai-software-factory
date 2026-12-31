# Execution Source Contract

Before writes verify the source and dependencies. Follow plan links in
tickets. Use `single_task` for bounded `direct`, `local_task` or
`factory_decompose_task`. Plans require a path and `approved_plan` as
kind and mode. Only Planning revises approved requirements.

## Source sufficiency gate

Lock outcome, scope, exclusions, acceptance, dependencies, constraints,
blockers, exact directives, source snapshot and approval. Report `hash`
as `source_hash`. `content_hash` covers raw bytes.

Missing facts, tools, access or approval block with a specific remedy.
Save unknowns and request even without a graph. Never infer contracts,
credentials or consent or weaken security, privacy or data safeguards.

For a direct request blocked before intake in a prepared source checkout,
use `.factory/.venv/bin/python -I -B` and
`factory.runtime.workflow_sources.lock_source(Path.cwd(), source)`.
Supply `text`, effective `directive`, applicable verbatim `no_plan_ref`
and `delegated_planning_ref`, and nonempty [acceptance](acceptance-data.md).
Save the returned JSON under a fresh path in `.factory/memory/`.

## Material semantic gap gate

Workers flag `semantic_gap_candidate` with facts, options, consequences
and directive. The coordinator checks all four for one decision.

1. Behavior, contract, security, acceptance, scope or outcome materially changes.
2. Locked sources, verified code and project patterns leave the choice open.
3. Options differ materially in nonlocal or irreversible effects, migration,
   compatibility or ownership.
4. No safe reversible local choice fits.

Otherwise justify the smallest compatible choice and continue.
For a gap stop dependent writes, preserve evidence, finish independent
authorized work and return this handoff.

```text
NEEDS_PLANNING
Source: {source_ref} ({execution_mode})
Evidence: {source, code and patterns checked}
Missing decision: {alternatives, affected requirements and dependencies}
Why execution cannot decide it: {consequences and local limits}
Directive: none | no_plan | delegated_planning
Routing: terminal gap | Factory Planning handoff
Suggested planning input: {files, logs, API/UI evidence}
Production writes: none | stopped; existing diff preserved
```

`no_plan` wins over delegation. A ban keeps `single_task`. For a ban or `none`
return the gap to the user without planning. Only explicit discretion (“decide yourself”,
“do not ask questions”) permits `delegated_planning`. Hand the locked source,
decision, evidence, exact directive and requested continuation to
`factory-planning`. Record `explicit_user_delegation` before investigation.

Before resuming without another checkpoint verify
[planning.complete](../../../gates/skills/planning/gate.md) PASS,
preflight, independent review, approval, coordinator report, plan and
policy hashes, scope and delegation for the same revision. Reconcile the diff.

## Approved plan tuple

Bind `plan_id`, `revision`, normalized `plan_hash`, `approval_state: approved`,
`approval_evidence` and `execution_scope`. Use `selected_scope: all` or an
approved boundary.

- Under `docs/plans/` or with canonical metadata require
  `canonical_plan_metadata`, `--phase approved`, `PLAN_READY`,
  `status: approved` and `approved_revision == revision`. No reapproval.
- Otherwise verify owner approval of these bytes and scope.
  `explicit_external_hash_approval` requires `external_approval` with
  `state: approved`, `source_path`, raw `content_sha256`, `selected_scope`,
  `approved_by`, `evidence_ref`.

On any mismatch preserve the plan. Return `BLOCKED_NO_APPROVED_PLAN`,
the failing fields, required authorization and no production writes.

## Accepted source and re-intake

Continue on accepted snapshots despite checkout edits. Review in-scope
changes against accepted criteria. Missing or corrupt snapshots mean
`SOURCE_DRIFT`. Never patch hashes. New runs recheck current sources,
documents and authority. PASS grants no authority.

Before re-intake verify scope, gaps and all source approvals.
Reconcile and stop active assignments. Resolve outstanding commands.
Use `workflow reintake PROPOSAL_ID REASON AUTHORIZATION` with
`--document PATH` per approved replacement. Refresh brief and checks.
Keep history, blockers, attempts and counters. New tasks or sources
need separate runs.

## Execution brief

Before nontrivial implementation freeze `execution-brief.md` in the artifact
language. Bind `run_id`, `source_hash`, `execution_mode`, `source_kind`,
`source_ref`. Record outcome, scope, exclusions, constraints, gates, blockers,
verified paths, behavior, patterns, discrepancies, sequence, commands,
risks, [bounded choices](../../../contracts/common/implementation-detail.md),
evidence and rollback. Report technical deviations.
