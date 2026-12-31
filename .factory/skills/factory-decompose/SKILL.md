---
name: factory-decompose
description: "Split an approved Factory Planning plan into reviewed project tasks with estimates and dependencies. Use for task lists or decomposition. Route raw requirements to factory-planning and implementation to factory-implement. External publication requires an explicit request."
---

# Factory Plan Decomposition

## Entry

Without an approved plan, stop before creating a run or tasks. Send the
open product decisions to Planning. Simple authorized work can enter
Implement directly. The approved plan is immutable. Approve only the task set.

Use a prepared source checkout. Report the missing route on installed-only projects.
Read [`.factory/contracts/common/project-policy.md`](../../contracts/common/project-policy.md).
Run `.factory/tooling/bin/cli project context --process decompose --audience coordinator`.
Read documents selected by the project profile in full, including architecture.
Set the artifact language for tasks and epics per
[`.factory/contracts/common/communication.md`](../../contracts/common/communication.md).
Keep technical identities, template headings and literal field values.

```sh
.factory/tooling/bin/cli decompose run init --request REQUEST --plan docs/plans/PLAN.md --destination tasks/BUNDLE --authorization OWNER_REFERENCE
.factory/tooling/bin/cli decompose run status --run RUN
```

Lock the approved plan ID, revision, hash, requirements and policy.
Keep `plan_content_hash` (bytes) and `plan_hash` (normalized text).
An unresolved product decision goes back to Planning via `returns.SEMANTIC_GAP`.
Give the question, affected scope and evidence. The run keeps its files
and lock. Stop before publication.

## Assignment and evidence

Claim each assignment once and bind the observed handle. Deliver
`decompose run packet --run RUN --dispatch TICKET --handle HANDLE`
with the source, instructions and evidence.

Assign vertical slices per [policy](references/decomposition-policy.md) and
[template](references/task-template.md). Link QA to flows and flows to operations.
Include QA tooling in estimates. Exclude QA execution time.

[Local output](references/output-contract.md) after review is one Markdown
file per task, plus generated `epic.md` for multiple tasks. Keep envelopes
internal. No new plan approval is needed.

Deliver [exact bytes and hashes](references/generation-contract.md#completion-handoff).
For the same approved revision resume the existing run. Recover the lock,
assignments, results and bundle via `decompose run history --run RUN`.
Match received hashes before requesting missing files.

1. Run the [gate in `.factory/gates/skills/decompose/gate.md`](../../gates/skills/decompose/gate.md).
   Return coverage gaps to the author for bounded correction. After any change run
   `validate` on all files, the manifest, dependencies, CAP/AC coverage
   and project checks. Finish the author assignment on PASS.
2. Assign a TaskReviewer independent of all authors. The first assignment reads
   the whole set without edits. For review and recheck send packet content
   directly. No scratch files. The request binds the checked set by `artifact_hash`.
   Submit the returned [report](../../gates/skills/decompose/review-contract.md)
   via `returns.assessment` with the packet's `request_hash`.
3. For repair use `authorize-repair` with the original reviewer as `--actor`,
   one `--allow` per file and `--reference` for authority. Bind that handle
   to a new repair ticket for the allowed files. Revalidate. Bind the same
   handle to a new read-only ticket. Require a fresh verdict on the
   complete corrected set before releasing the reviewer.

## Handoff

Install only the approved set in an unoccupied directory. Report the path,
task IDs, run ID and unchanged plan identity. Authorized Implement may consume
the completed run. External tracker or PR publication needs an explicit request.

A new approved revision needs a new run, source lock, fresh assignments,
full decomposition, checks and review. Prior work is reference only.
