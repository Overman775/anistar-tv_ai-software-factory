# Factory Implement entry and recovery

## Entry

Follow [Factory Implement](../skills/factory-implement/SKILL.md#installed-run) in the controlling checkout. For follow-ups compare prior results and remaining work against the new source, scope and [risk](router.md#select-the-team).

## Operator recovery and diagnostic operations

For installed runs inspect the saved address with `factory runs status RUN`. Use `factory runs recover RUN` on that run only. Reconcile [run, node and dispatch](../skills/factory-implement/references/shared-state.md) before acting. Never substitute sessions or start a second execution.

**Only for authorized direct work in a [prepared source checkout](README.md#source-development)** use `.factory/tooling/bin/cli workflow prepare-workspace`, [publish the graph](README.md#configuration-and-preparation) and initialize before edits. Respect the commit boundary.

## Intake

One Ledger per workspace and fixed batch. Check sources, approvals, tasks, ownership, scope and profiles against current evidence. Use accepted snapshots via `workflow read-instructions - PATH...` and `workflow read-project`.

## Graph and verification

Use `workflow status` for eligible work, stops and limits. Resolve a fact via `workflow resume-task TASK EVIDENCE --stop STOP_ID`. For changed risk, dependencies or placement hold affected work, preserve diff and evidence, quiesce assignments and `revise` with reasons. Preserve required dependencies, history, findings, checks and budgets. Changed requirements or authority need [re-intake](../skills/factory-implement/references/execution-source-contract.md#accepted-source-and-re-intake).

Apply [risk and independence](router.md#select-the-team). Give Judge the accepted scope, all applicable AC, review criteria, mandatory checks, current files and primary evidence.

## Gates and corrections

Only the coordinator grants execution, corrects or accepts. Get action, target and budget from status and `workflow explain NODE --dispatch TICKET`. Follow [correction](README.md#correct-a-failed-assignment-or-hand-off-a-blocker) and [escalation](router.md#named-profiles-and-escalation).

Return proven defects to the authorized writer with dispatch, source, paths and evidence. Supply relevant missing or truncated diagnostics from the verified log within approved access. Never edit or format the candidate as coordinator.

Open a separate BugHunter assignment for each new unclear symptom or contradiction. Reinvestigate unexplained recurrence. Preserve prior diagnoses and independent findings.

## Sessions and recovery

Follow [checkpoints](../contracts/common/agent-checkpoint.md). Count reserved, running and unknown work against configured limits, actual host slots and quotas. A free slot never authorizes a profile or model change. Serialize `project-checks`. Quiesce writers before verification.

Verify actual tools, role, adapter, model, effort and permitted defaults. Bind the observed handle. Deliver the accepted packet, full mandatory reading and pinned references. Recheck context on continuation and capacity on roster changes. Retry identical mutations with the same key.

## Unknown delivery

Keep ownership and capacity. Reconcile original session, turn, backend, diff and artifacts without resending. For recovered output use `workflow resolve NODE running EVIDENCE --dispatch DISPATCH_ID`. Verify termination, report and receipts before `workflow finish NODE REPORT_ID`.

Resolve confirmed terminal failure or cancellation to `blocked`. Retry only with proof and [recovery budget](README.md#repair-revision-and-recovery). Only unbound unsent creation may return to `reserved`. ACP `not-received` requires proof of nondelivery, no acceptance receipt and no pending transport. Keep uncertainty `unknown`.

## Reconciliation

Use the offered action and exact ticket. Acknowledge consumed results via `ack-result NODE DISPATCH_ID`. For [approval holds](README.md#continue-after-an-external-approval) show destination, SHA-256 and request ID. Wait for the owner. Record blockers and continue authorized independent work.

## Teacher at run completion

[Finalize](../skills/factory-implement/references/shared-finalize.md) covers integration, the task and run conclusions, verified archive and cleanup. Require confirmed writer termination and current receipts on the accepted sources and final tree. Report outcome, gates, limits and history path separately. Keep the run ID. Handle its single [Capture event](../skills/factory-lessons/references/dispatch.md) when present. Cancellation creates none.
