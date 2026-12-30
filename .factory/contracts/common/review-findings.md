# Review findings in Implement

Applies to Judge, Verifier and correction owners within one run. The ledger stores
findings by task and stable `REV-1` ID; IDs may repeat across different tasks.
Dispatch includes current task `review_findings`; integration also receives predecessor
findings with task-qualified IDs. History remains in the ledger.
Omission, retry, session replacement or graph/source revision never deletes findings.

Judge reports review findings in `findings`.
```json
{"id":"REV-1","status":"open","blocking":true,"owner_role":"implementer",
 "summary":"Describe the defect and location","evidence":"Reproduction or code reference"}
```
Assign writing to the task's Implementer or DocWriter. Route a request for
another registered check to the engine through the coordinator.
The coordinator routes corrections to that role; ambiguous ownership requires
review diagnosis before registration. Identity, owner and blocking classification
are stable; dismiss a mistaken finding with evidence instead of weakening it.
For a proven wrong owner, the independent reviewer records the observed cause and
why the assignment is incorrect, preserving the record and evidence. Register the
remaining defect with a new task-local ID, actual owner and classification. Reopen
the same ID for recurrence of a correctly attributed defect.

The assigned owner reports `finding_updates` (not closure in `findings`):
```json
{"id":"REV-1","status":"ready","evidence":"Changed paths and verification"}
```
Judge rechecks the correction and includes the ID in `findings`, with
`status: fixed` and evidence, or `open` if still broken. `fixed` requires a ready
handoff; only a reviewer may dismiss with evidence or reopen. Rechecking a closed
item may refresh fixed/dismissed evidence. Optional identity fields must match.
If the draft is rejected, restore or omit the changed field. Record the recheck
in evidence and resubmit on the same assignment.
Every blocking ID must be explicitly addressed before APPROVE, including previously
closed IDs. An omitted open/ready item remains unresolved. Later source/file or
graph revision invalidates closure evidence and requires renewed review.
Verifier PASS likewise includes every blocking Implement ID in `findings` with
its original task and ID, closed status and fresh evidence. Correct omitted IDs
and resubmit on the same assignment. Standalone Code Review IDs are separate.

Verdict/outcome mapping: APPROVE/PASS, NEEDS_WORK/FAIL, RETHINK/BLOCKED,
BLOCKED_TOOL_ERROR/BLOCKED. A review that records an open blocking defect and
requests an additional check before repair may use NEEDS_WORK/BLOCKED only with
stage_result CHECKS_REQUESTED. This preserves known defect ownership while the engine
checks the same candidate; it does not close the finding or authorize acceptance.
FAIL_* stage results cannot accompany PASS; BLOCKED_*
requires BLOCKED. Author-stage PASS means handoff, not acceptance of open findings.
For each attribution, use the current task and evidence. An open or ready blocker or
stale closure prevents that task's new acceptance and any APPROVE covering the item.
A blocker in another task alone does not prevent independent local acceptance.
Integration and completed archive require fresh closure of all in-scope blockers;
an earlier local acceptance cannot override a later blocker. This does not authorize
a second accept for a completed node or bypass other gates. Nonblocking notes remain
visible without blocking acceptance.
The helper enforces recorded transitions, not correctness of the fix or evidence.
Standalone Code Review and findings from other roles keep their existing contracts.

## Integration findings and failed verification

Integration packets include predecessor findings keyed `task_id:REV-n`, task/source
map and writer nodes. Report `task_id` and `id` as separate fields; IDs remain
scoped to their original task. For a new predecessor finding include explicit
`owner_node_id` matching a writer in that task and its `owner_role`:
```json
{"task_id":"slice-a","id":"REV-2","status":"open","blocking":true,
 "owner_role":"implementer","owner_node_id":"write-a",
 "summary":"Describe affected behavior","evidence":"Command, error and diagnosis"}
```
A failed integration Verify receipt remains diagnostic evidence. It cannot alone
authorize correction of a predecessor author. Use an admissible review finding under
the [correction evidence rules](../../workflow/README.md#correct-a-failed-assignment-or-hand-off-a-blocker).
If no route is available, hold the correction and diagnose. The subsequent
verification records the recheck. Historical Tester findings retain provenance.
Judge retains authority over Judge-origin findings and the independent verdict.
Preserve budgets and invalidate dependents including integration before rerun.
Only that assigned writer node can mark its finding ready. Integration review
explicitly rechecks all predecessor blocking findings, including prior closures,
and records current source-task file hashes. New writes invalidate these closures;
archive never bypasses freshness. Original task history remains intact.
