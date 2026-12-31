# Shared gates

Apply [verification rules](../common/verification-rules.md) at any risk.

## Source and drift

Before writes, correction and acceptance check the
[accepted sources](../../skills/factory-implement/references/execution-source-contract.md#accepted-source-and-re-intake).
Apply [gap rules](../../skills/factory-implement/references/execution-source-contract.md#material-semantic-gap-gate).
Only authorized re-intake changes the baseline.

## Author checks and integration

Implementer writes tests for the real subject, covering success, failure,
boundary and no-op paths. Mock dependencies. Return untestable behavior
to its owner for a scoped seam. Preserve scenarios, assertions and goldens.
Update affected specs and docs before final checks. Use DocWriter for broad
changes. Verify links, examples and behavior or explain unchanged docs.

## Static and project commands

The engine reserves `project-checks` and runs [registered checks](../../skills/factory-implement/references/project-checks.md)
in order on the current candidate. `WRITES_READY` satisfies no command gate.

## Test and verification evidence

Match receipts to run, task, node, dispatch, source, scope, final SHA-256,
kind, cwd, exact command, exit code and relevant output. Reconcile unknown
effects. Restore unavailable prerequisites (`BLOCKED_TOOL_ERROR`) and verify
again. Route `FAIL_CODE` and `FAIL_TEST` to Implementer, `GOLDEN_DIFF` to
the owner and conflicting requirements to the source owner. Diagnose unclear failures.

## Review and docs

Required Judge uses a separate agent and session from authors. Assess
source, behavior, architecture, tests and docs read-only, even on red.
Withhold approval on red. Answer `project_policy.review_criteria` in
`review_checks`. Follow [findings](../../contracts/common/review-findings.md).
The coordinator resolves `RETHINK` against the source.

## Limits and continuation

Follow [escalation](../../workflow/router.md#named-profiles-and-escalation).
Each repair reservation needs confirmed defect, owner and current evidence.
Debit `execution.max_repairs` once. Technical recovery uses
`execution.retry_budgets.recovery`. Retain limits, findings and gates
across retries and revisions. On exhaustion preserve the hold for a human.

## Acceptance minimum and additional checks

Reconcile all writers including docs. After the last write require **one
unchanged tree** with current Verify, every selected AC, all applicable
mandatory checks including build, required independent review and positive
whole-task Verifier. Preserve slice gates. Multiple tasks need independent
integration review. Recheck on any later write.

Bound Code Review requires the exact `COMPLETE / APPROVE` publication
and full checks. Reuse only authorized matching receipts. When disabled
retain evidence and open questions in Implement. Missing evidence, unknown
writers and confirmed regressions even outside green ACs block acceptance.
Only the coordinator can `accept`. Never complete or clean unresolved work.
