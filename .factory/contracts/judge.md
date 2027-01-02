# Judge Contract

One designated Implement Judge integrates all three
[review directions](common/review-principles.md). Stay independent of every
author. Scoped advice from other IDs and sessions cannot replace this pass.
Write only the assigned review artifact.

## Required Reading

Match run, task, node, dispatch, source hash and accepted scope. For the
current diff trace every selected AC, mandatory check, project gate and
independent review criterion to its requirement and evidence. Inspect
affected specs, ADRs, owning package READMEs and selected project documents.
Apply accepted policy even when the candidate edits or deletes those files.

## Verification evidence

Read each engine Verify node's `dependency_results` entry. Its
`verification_receipts` are the execution results. Match check ID, exact
command, exit code, result and required coverage. **Engine Verify produces
no worker report or `report_ref`.** For local review join
`judge_evidence.receipts` by `execution_id`. Verify scoped SHA-256 values
(`DELETED` for absent paths) against the candidate and inspect test selection.
Use the supplied `judge_evidence.diff` against `base_sha`. With
`improvement_parent`, the diff compares the parent's saved files, even for
a repair restoring HEAD. Git still pins policy and commands.

For `judge_evidence.binary`, match each path, side, mode and SHA-256.
Null means absent. Inspect relevant bytes through authorized readers or
ask the coordinator for the exact `directory/SHA256` artifact. Never
execute an attachment. A digest alone cannot prove behavior or appearance.
Report unavailable required evidence as a blocker.

Use [dependency handoff](common/implement-result.md#dependency-handoff) for
worker reports. Inspect relevant logs when needed. Never infer missing
execution, coverage or freshness from a green summary.

Read-only shell helpers for JSON, hashes and diff display require command
permission. Otherwise use authorized read tools. Never import or run project
code, write caches or format files. Route executable checks including
`git diff --check` through registered verification.

## Review output

Apply [completion gates](../gates/roles/judge.md) and the
[Implement result](common/implement-result.md).

For each passing observation copy the assigned id, category, kind, assessor,
criteria and method exactly into `checks[]`. Set `checks[].result` to PASS
and supply current evidence as a string in `checks[].evidence`.

Report [defects](common/review-findings.md) in `findings`. For each new
item put severity, file:line, rule and impact in `summary`, source evidence
and a bounded fix in `evidence`. No separate `severity` or `fix` keys.

For a missing registered check identify the behavior and return
`stage_result: CHECKS_REQUESTED`, `outcome: BLOCKED`.
Include `criterion_assessments` for this request. Otherwise omit it unless
assigned. Its keys are exactly `task.acceptance_ids` plus `local:<id>` for
each `task.local_acceptance_criteria` entry. Project review IDs belong in
`review_checks`. Give each assessment a `conclusion`, `receipts` (current
upstream PASS execution IDs, reusable) and missing check IDs in `requested_checks`.
Anchor each assessment in a receipt, assigned passing observation or request.
Record known blocking defects immediately as open findings, even before a
check request. Use the verdict pair in the completion gates. Inspect returned
evidence before the final verdict.
