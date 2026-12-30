# Factory Implement entry and recovery

## Entry

Work from the controlling Git checkout. Use the
[execution source contract](../skills/factory-implement/references/execution-source-contract.md)
to qualify the owner's complete request. Resolve its task scope, accepted
source, project policy, router, checks and applicable role instructions.
Read the installed project context for each relevant path with
`factory project context --process implement --audience coordinator --scope PATH`.
Intake pins the approved inputs and policy. Use the
[source configuration commands](README.md#configuration-and-preparation)
only when developing from a source checkout. Take an unresolved semantic
gap to the owner or Planning as the source contract directs.

Prepare JSON ProposedGraph outside the checkout. Use empty `nodes` and
`agents` for an ordinary graph-built proposal. Preserve the exact authorized
request, directive, scope and checks. Publish with
`factory runs propose --file PATH --json`. For an approved plan pass
`--plan PATH --source-id ID`; add `--scope`, `--ac` and the published
`--decomposition RUN` as applicable. See the [installed steps](README.md#isolated-runs).

Submit the returned proposal ID and follow one watch. Control owns
preparation and scheduling. Runtime owns worker delivery, correction,
verification, acceptance and archival. Present open owner questions with their
task and question IDs. Relay only the explicit reply through `runs answer`.
Report the terminal outcome and verified accepted evidence, or the exact
blocker. A portable export is a separate explicit operation, not a required
per-run artifact.

## Operator recovery and diagnostic operations

For an explicitly authorized direct workflow in a prepared source checkout,
use [source development](README.md#source-development) through [finalization](#history).
`--accept-local-commit` belongs to installed submission. A direct workflow can
leave the changes in the checkout without a commit. For Native assignments,
check the host's exposed agent tools and use its configured adapter. The login
status of a separate shell client does not establish Native availability.

For an existing installed run, keep its original address.
From the attached checkout, use `factory runs status RUN` or
`factory runs recover RUN`. Reconcile the exact run, node and dispatch. For workflow-level diagnostics
read the accepted instructions and project snapshots in the workspace of that
run. Use `workflow read-instructions - PATH...` and `workflow read-project`.
Active assignments keep their pinned policies, model and adapter. Never
substitute a worker session or start another execution of the same run.
See [coordinator communication](../contracts/common/agent-checkpoint.md).

Use `factory` from the attached checkout. Source-development and historical
manual procedures below use the source launcher. `prepare-workspace`,
`workflow init` and manual transitions are for authorized lower-level
operations, not a second path to drive an installed run.

## Intake

One active Ledger per assigned workspace, with a fixed batch of direct tasks,
intents, approved plans or decomposed tasks. Resolve each source using
[execution source contract](../skills/factory-implement/references/execution-source-contract.md); preserve hashes and
approvals. New unrelated tasks need another run. A follow-up records its bounded
new delta without inheriting completed gate verdicts. Coordinate shared provider
quotas across checkouts. Planning owns product decisions and immutable approved
plans; Decompose owns published vertical tasks. The parent coordinates; even
small product edits go to an Implementer, not a root-only editing exception.

Lock intended behavior, exclusions, criteria and risk. For a direct source, copy
the complete request into `text`, excluding credentials, and check it against the
original. Preserve explicit no-plan and decision-delegation wording verbatim in
`directive`; use `none` only when neither appears. Apply the source contract's
directive precedence and Material Semantic Gap Gate. Technical graph preparation
is not a new semantic approval gate.

Inspect code before asking for missing product decisions. Self-contained requests
need no mandatory Planning; planning-only requests go to Planning or stop without an Implement run, assignments or product edits. Reuse an
execution sketch only after checking sources, checkout and available profiles;
otherwise build it before dispatch.

Approved outcomes, exclusions, checks and explicit constraints bind. Technical
reassignment/reordering within them needs a recorded reason, not new approval.
Changed product semantics, permissions or scope return to the source/planning
owner. Never rewrite approved sources to match bugs. Retain original and revised
graphs in history.

## Graph and verification

For new installed submissions use the [public proposal entry](#entry). IDs, coverage, parent edges and prerequisites are verified from that run. Supply write scope, investigation objective, relevant public surfaces, binding directives and mandatory gates. Use empty nodes and agents for the ordinary graph-built route. The public submission initializes the Ledger inside the assigned Runtime.

`workflow status` shows eligible nodes, source stops, selected roles and required checks. Resolve a named external fact with `workflow resume-task TASK EVIDENCE --stop STOP_ID`. Worker packages include their exact inputs, scope, authority, evidence and requested result. [State contract](../skills/factory-implement/references/shared-state.md) · [CLI](README.md)

## Gates and corrections

Read the offered operation, target, evidence and remaining budget in `workflow status`. Inspect `workflow explain NODE --dispatch TICKET` for the recorded route. Qualify a confirmed finding with owner and affected paths. State what is still unknown when evidence cannot identify the cause. The graph checks the permitted transition again on mutation. Only the coordinator can issue a correction, grant an additional check or accept a result.

Route an unambiguous failure to its authorized owner with the current source,
author dispatch and exact evidence. Integration and linked Review evidence must
meet their recorded correction route. For an unexplained or contradictory symptom,
use the established diagnosis process; retain prior diagnosis as history. Preserve
dependencies, open findings and independent review. A correction decision does
not debit the task repair budget: reservation of the repair does. Replaying the
same decision or delivery is idempotent. Changes of cause, profile, revision or
session do not reset the limit. Exhaustion holds the task; budget is not authority.
If an applicable limit prevents mandatory fresh evidence, hold and refer the decision
under the configured exhaustion policy per [gate result](../gates/result-contract.md).

Refer to [verification rules](../gates/common/verification-rules.md) for the evidence standard. Implementer hands over code, tests, documentation or the basis for current documentation; the engine executes scoped or integrated checks. Judge assesses the current AC evidence and can request additional verification. Retain open findings and the original review subject when recording new receipts.
Preserve the authorized scope and required gates on every graph revision.
Moderate and high risk require an independent Judge. An owner request for
independent judgment also requires Judge at low risk. In either case, reassess
capacity and remaining limits before dispatching the revised team. Once all
relevant writers stop, run Verify and required independent review on the same
unchanged snapshot. Refresh affected evidence after later edits.

## Sessions and recovery

After reservation resolve the selected profile's model alias through the same pinned
configuration's `models` entry, including ID, effort and adapter. A role default
cannot override the selected escalation profile. Preserve authorized backend defaults;
block genuine absence or drift. Bind the observed handle and actual model identity.
Deliver only the accepted packet. A reservation alone does not prove a worker started.
Scope mandatory reading to the decisions of this assignment. Include every
applicable requirement. For optional background give a precise locator in the
accepted version when the worker has access. Keep other roles' reading with their
assignments. A matching handle or identical text cannot establish retained context.
Reconcile a lost reply against the stored ticket and host. A quiet worker remains
active until terminal evidence arrives. Retry an identical mutation with its original
key. Read status after a pause and preserve the remaining budget.

Runtime admits ready work under graph dependencies and configured resource limits.
Active and unknown reservations hold capacity. `project-checks` is exclusive.
Before a manual launch, the coordinator or adapter separately checks actual host
slots and provider quota. Hold dependents without dispatch. A free slot grants no
authority to change role, model or adapter. Reassess on roster changes. Reconcile
status before replacement.

## History

For source-development manual operations follow [finalize](../skills/factory-implement/references/shared-finalize.md), then
[cleanup](../skills/factory-implement/references/shared-cleanup.md). Commit, push,
publication, live tests, golden changes and destructive cleanup retain their
explicit authorization rules.

Record workflow transitions in `.factory/memory/workflow.sqlite3`. Use the final
summary for source versions, assignments, changes, checks, findings, retries,
unresolved work and measured usage (`null` when unknown). After all workers stop,
place additional evidence under `.factory/memory/history/<run-id>/` and archive
the completed or cancelled run. Record its run ID and database path. The journal
retains the original packets, reports and transport logs, which may contain sensitive data.
For a direct run, follow [Finalize](../skills/factory-implement/references/shared-finalize.md)
through status, `workflow verify-history RUN_ID`, and the applicable Teacher handoff.
Stop on verification failure and preserve state. On success `cli workflow clean`
verifies the inventory, removes its working copies and releases the current run slot.
For later inspection use `list-artifacts` and `export-artifact`.
Report any failed archival or cleanup with the remaining path and cause.

## Final integration execution

Slice acceptance releases its own dependents. Multiple tasks require one integration
depending on every predecessor, with union scope and independent review. After writers
stop, verify all selected criteria and mandatory project checks on one current combined
snapshot under the [verification rules](../gates/common/verification-rules.md);
retain earlier evidence as history. Passing slices or acceptance tests do
not cancel required checks or confirmed in-scope regressions. For an owner-requested
verdict, set `independent_review` and `owner_review_ref`. If a task-level acceptance
observation needs Judge, set `assessor: judge`. Judge independently assesses the source
and candidate; preserve upstream hypotheses. The engine executes registered checks.
Record actual checks, exclusions, source and revision.

## Reconciliation

Use the returned action and exact run, node and ticket for every handoff. Reconcile a recorded execution before issuing another command. Acknowledge each consumed terminal result via `ack-result NODE DISPATCH_ID`. Successful finalize records any outstanding acknowledgements atomically with the archive. For an approval hold, present the bound `approval_request` in the handoff, including destination path, candidate SHA-256 and request ID. Wait for the owner before resuming. For a missing or ambiguous rule retain the reported branch, facts and reason. Healthy independent branches can proceed while that branch waits.

## Task guidance

| Work | Additional guidance |
| --- | --- |
| Feature | [feature](../skills/factory-implement/references/feature-pipeline.md) |
| Bug | [task](../skills/factory-implement/references/task-pipeline.md) |
| Refactor | [refactor](../skills/factory-implement/references/refactor-pipeline.md) |
| Tiny bounded change | [fix](../skills/factory-implement/references/fix-pipeline.md) |
| Read-only exploration | [explore](../skills/factory-implement/references/explore-pipeline.md) |
| Diagnosis only | [debug](../skills/factory-implement/references/debug-pipeline.md) |
| Documentation only | [docs](../skills/factory-implement/references/docs-pipeline.md) |

These are domain requirements/examples, not fixed agent sequences. The source
contract still controls semantic gaps and source revisions. Minimality preserves
security, error handling, accessibility and required tests. Prefer established
helpers, platform features and installed dependencies before new abstractions.

## Final report

Report actual outcome, completed slices, agents/models used, checks, review kind,
docs updates, unresolved work and history path. Apply the execution and gate status
distinction in [verification rules](../gates/common/verification-rules.md). Keep canonical instructions in English. Follow the
[communication contract](../contracts/common/communication.md) for messages
and the history artifact.

## Teacher at run completion

Successful archival records the Capture event. It retains the archived run ID
across cleanup and owner input. Cancellation creates no Capture event. See
[Teacher assignment](../skills/factory-lessons/references/dispatch.md) for
the explicit knowledge workflow.
