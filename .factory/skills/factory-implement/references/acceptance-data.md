# Implement acceptance data

Before dispatch compare each source to its `acceptance` array of
`{id, applies_to, requirement, verification}`. Match canonical approved
plans exactly. Only an explicitly bounded `selected_scope` permits
`selected_acceptance_ids`. Unselected criteria stay outside this run.
Check translation manually.

## Workflow data and results

Each task declares `acceptance_ids` and `required_checks`.

- With a full parent registry, list only complete closures in `acceptance_ids`.
  Contributions use `contributes_to_acceptance_ids` and `parent_plan_ref`.
  Require `local_acceptance_criteria` for contributors even with no closures
  (`acceptance_ids: []`). Refer to local criteria as `local:AC-01`.
- For standalone `factory_decompose_task` with no parent closure, put local
  criteria in source `acceptance` with `acceptance_origin: task_local` and
  `parent_plan_ref`. Show parent AC as `—`. Task IDs refer to this registry.
  Retain parent contributions as provenance.

Local acceptance cannot close parent criteria. Verify every selected
parent criterion at integration with independent review. In both
`acceptance_ids` and check `criteria`, use bare IDs for the integration
task's own source and prefix every other source (e.g. `AC-01` and
`B:AC-01` for primary A and secondary B). Keep focused slice checks
and required early review. At integration or on the sole task, check each
behavior and their interaction on the final files. Run full project gates
and whole-request verification. See
[project checks](project-checks.md) and [final gates](../../../gates/skills/implement.md).
A Worktree conflict holds its authors' contributions. Returning an accepted
archive to the original checkout requires explicit owner apply.

One check can cover multiple criteria and vice versa. Set `criteria` on
checks. For required `kind: observation` use `category: acceptance`, a
concrete `method` and `assessor: judge` for independent judgment or
`assessor: verifier` for Verifier observation. Use `independent_review`
for an independent verdict with `owner_review_ref` when owner requested.

### Required handoffs

Only when the source requires durable downstream facts, preserve the
requirement at intake. Assign the predecessor an observation against that
criterion. Give its author the required behavior and rationale, paths,
interfaces, checks and limits to report. Identify the fields by run, node
and dispatch. Require comparison with source and applicable documents.

Verify what `finish` retained via `dependency_results[author_node].report_ref`
or the exact ledger report. Memory and separate files cannot establish this.
Distinguish unknowns and `NOT_RUN` from omissions. Fail on missing or
ambiguous required facts. Assigned Judge or, when optional and absent,
the coordinator validates the comparison. At integration retain the handoff
as process evidence only.

## Migration and limits

Require current passing receipts for every mandatory command. Inspect actual
coverage, environment and declared inputs. Diagnostics cannot replace a
required result. Revisions may strengthen checks. Semantic changes require
authorized re-intake. Preserve incompatible records and re-intake from
approved sources. Never upgrade an active ledger in place, reset budgets
or infer authority for live calls, goldens or publication.
