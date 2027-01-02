# Agent Checkpoint Contract

Coordinators use this for every delegated handle. For an in-session pass
validate the same role-owned artifact and Done Signal on return.

## Coordinator communication

Build the current process, role and stage packet with purpose, scope, inputs,
constraints, result and artifact language. Give workers
[Worker Rules](worker-rules.md) and their own contract. Check actual autoload
and isolation. Avoid inheriting the parent transcript by default. Disclose
isolation limits. Preserve original sources alongside summaries or translations.
Follow [communication](communication.md). Combine material updates, decisions,
blockers and questions. Skip unchanged status.

## Parent Wait Loop

Use the active host adapter and only exposed operations. Host capabilities
determine how to observe work, never whether silence is failure. Prefer events.
With a blocking call wait for return, then validate the handoff. Inspect
available status when needed and stay responsive to user steering.
Ask for a checkpoint when useful for visibility or a reported blocker.
Before context exhaustion, preserve changed paths, unfinished work,
open decisions and evidence references in the current handoff channel.

Silence is not failure. A wait timeout means only that no event arrived
during this poll. Missing artifacts and unchanged status do not terminate
running work. No timed nudges, duplicate launches,
replacement or failure inference. Never run two writer roles concurrently
against the same owned target.

## Allowed Interruption

Before interrupting preserve source lock, user changes and the last valid
artifact. Report what stopped and why. Only these events permit interruption.

- explicit user cancellation, replacement or redirection,
- terminal runtime failure requiring cleanup,
- a reported blocker requiring a stop before authorized work can proceed,
- a duplicate writer, stopping the newer conflicting handle.

## Completion and Failure

On return verify the Done Signal, contract headers, source lock, artifact
and evidence. Identify a terminal runtime failure, a role-defined blocker
or failure, or an invalid handoff that cannot be repaired from its last
checkpoint. A missing host capability alone establishes none of these.

## Recovery

Reconcile a lost response with process status and the original ticket.
Recover only after explicit failure or an invalid returned handoff and
confirmation the original has stopped. Preserve diffs, artifacts and prior
observations. Planning and Decompose keep exact delivered bytes. Review
retains healthy directions and confirmed findings.

Use the process's recovery and revision limits. Implement technical recovery
has a separate budget from defect repair. If permitted recovery also fails
or yields an invalid handoff, report `BLOCKED_AGENT_FAILURE` with role,
last valid stage, artifact, recovery attempted and exact resume action.

## Same-Run Role Continuation

Implement identity is run plus logical agent. Before reuse check assignment,
snapshot, permissions, specialization, instructions and context. Sources can
differ. Other processes have their own limits.

Confirm the previous writer stopped before replacement. Retirement alone
proves nothing. Hold capacity until host, diff and artifacts reconcile.
Record termination proof, reason, old handle, new epoch and handle.

A role or profile change requires a fresh physical session. Give the new
worker a self-contained packet naming the profile and fresh start, task,
node, dispatch, request, goal, source hash, scope, decisions, prior outcome
and limits, user restrictions, diff, files, artifacts, findings, checks and next work.
Preserve counters. Independent review requires a separate assignment,
its own budget and a session independent of the author.

At terminalization use supported close operations. If unavailable record
known terminal status and any retained host capacity.
