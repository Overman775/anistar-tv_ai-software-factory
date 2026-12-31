# Implement result

Follow [handoff](implement-handoff.md). Complete assigned verification
before the Done Signal. Return every selected project gate check. The host
derives `gate_results`.

## Dependency handoff

Read `dependency_results` by node. Engine Verify supplies
`verification_receipts` directly. A worker's `report_ref` identifies its immutable report.
Inspect originals for evidence outside summaries. Use the assigned reader
with exact IDs even after archive. Reject mismatched identity or content.
Request inaccessible evidence. Independently compare current files with
requirements. Preserve reasons, interfaces, constraints, unverified behavior
and open findings. Cite logs by path.

## Review

Judge PASS requires independent `APPROVE`. Follow
[findings](review-findings.md) when supplied. For each selected
`project_policy.review_criteria` entry give its `id`,
`review_checks[].result` (PASS or NOT_APPLICABLE) and nonblank string
`review_checks[].evidence`.
NOT_APPLICABLE needs `reason` and cannot hide a defect.
