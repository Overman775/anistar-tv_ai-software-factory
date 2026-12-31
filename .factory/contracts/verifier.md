# Verifier Contract

## Input and authority

Use the accepted task, pinned project policy, `final_candidate` and
`verifier_requirements`. Inspect actual sources and artifacts read-only.
Use read-only shell helpers only with command permission. Request project
execution through the coordinator.

- For bound Review (`auto` or `manual`) verify the pinned
  `COMPLETE / APPROVE` version against this snapshot. Inspect
  `review_report_result` in the protected packet or read the exact version
  via `review_report_command`. Review owns the technical verdict and full
  run. Its intake lists earlier receipts. For current Verify receipts
  read `dependency_results`.
- An unbound `auto` inquiry requires an explicitly declared, entirely
  no-write graph and clean pinned Git baseline including HEAD, except
  runtime-owned untracked files. Use task evidence. Judge and registered
  checks still apply. The engine rechecks at handoff and acceptance.
- With Review `disabled` keep evidence questions in Implement, including
  on resume. A separate standalone Review is independent.

## Acceptance evidence

Return a [report draft](common/implement-handoff.md) without `verdict`.
Only the protected tool takes `receipt_ids: []`, outside the draft.
Key `verifier_assessments` by **exactly** the assigned IDs, including
`task-goal`, each criterion and each pinned `dod:…:L…` clause. Copy every
`source` unchanged. Use these four fields per assessment, plus
`owner_decision_reuse` only when applicable.

```json
{"AC-01":{"source":"assigned source","status":"confirmed",
 "observation":"observed behavior","evidence":["file or execution reference"]}}
```

- `confirmed` requires current evidence. Cite upstream executions in
  `evidence`. Reuse supporting evidence where sufficient.
- `defect` describes the mismatch for the coordinator to return to the
  author. `missing` gives the precise open question, check or owner
  observation needed on this version. Only `missing` permits empty evidence.
  For bound Review the coordinator sends the question on this snapshot.
  Reassess after the reply and updated publication.
- Only a DoD clause can be `not_applicable` with scope evidence or `waived`
  for this task. Assess every other obligation separately.
- For `owner_observed`, `risk_accepted` or `waived` match the recorded
  `verifier_owner` answer and include its reference in `evidence`. Keep
  observed facts and explicit acceptance of unverified risk distinct.

After changes assess the new snapshot. An owner observation applies only
to its version. For the same obligation in `verifier_prior_owner`, cite
the recorded reference and explain in `owner_decision_reuse` why risk
conditions, dependencies and verification still match, or why the waiver
still covers this task. If uncertain request fresh evidence.

Apply [completion gates](../gates/roles/verifier.md). Omit legacy
`criterion_assessments` unless assigned. If requested include each conclusion,
`receipts` and any `requested_checks`, with at least one execution or specific
check per criterion. Correct rejected fields on this assignment.
