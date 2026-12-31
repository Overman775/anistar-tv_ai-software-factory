# Workflow state

Installed Runtime keeps the ledger in the bound project store. Source
development uses `.factory/memory/workflow.sqlite3`. The saved graph and
receipts determine the result. Planning and Decompose own separate runs.

## Identity

- Run → source → slice → task → node → dispatch. Each task pins one source
  snapshot and hash. For joint work lock a combined source with every
  contributing ID and hash. Preserve scope and approvals.
- Logical agent → physical session and epoch. A role name cannot identify
  an agent. Check the current assignment and source before continuation.
  [Session changes](../../../contracts/common/agent-checkpoint.md#same-run-role-continuation)
  preserve counters, findings and prior evidence.
- Nodes record dependencies, ownership, profile and shared resources.
  Reserved, running and unknown work holds capacity. Check actual host slots
  and provider quotas. A ledger cannot coordinate unrelated workspaces or
  provide OS isolation.

## Evidence

Bind each [handoff](../../../contracts/common/implement-handoff.md) to run,
task, node, dispatch, workspace, source hash and brief, permitted paths,
selected documents and unique output location. Keep transport files separate.
Delivery alone proves no result. Read
[dependency evidence](../../../contracts/common/implement-result.md#dependency-handoff)
by exact identity.

Checks record kind, cwd, command and observed exit. Verify and review the
same final scope and SHA-256 values (`DELETED` for absent files). Integration
covers all task scopes. Superseded snapshots remain historical.

Retain blocked state for repair. Preserve prior reports when invalidating
dependent evidence. Follow [graph revisions](../../../workflow/orchestration.md#graph-and-verification)
for technical changes, [correction budgets](../../../workflow/orchestration.md#gates-and-corrections)
for repairs and [intake](../../../workflow/orchestration.md#intake) for a new task.
