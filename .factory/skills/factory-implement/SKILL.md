---
name: factory-implement
description: "Submit a bounded task, intent, or approved plan to Implement Runtime and follow its event stream through completion."
---

# Factory Implement

Qualify the original request from the controlling checkout using the
[execution source contract](references/execution-source-contract.md) and the
[orchestration entry](../../workflow/orchestration.md#entry). Use Factory Planning
for semantic planning and Factory Code Review for review-only work.

For explicitly authorized manual work in a prepared factory source checkout,
follow [source diagnostics](../../workflow/README.md#source-development) and
[manual coordination](../../workflow/orchestration.md#operator-recovery-and-diagnostic-operations).
Use the assigned host adapter and respect the owner's commit boundary.

For installed submissions, follow the [run commands](../../workflow/README.md#isolated-runs).
For a write task or private Worktree start, obtain the owner's explicit authorization
for the local commit before adding `--accept-local-commit`. For a private start,
include the previewed paths and snapshot digest. For a read-only Shared task use
`factory runs submit --key KEY --task PROPOSAL_ID`.
Keep the key and exact inputs for retry, and retain the returned run address.
Open `factory runs watch RUN` once and let it follow the run to a terminal outcome.
On a lost connection resume with `factory runs watch RUN --after CURSOR`, using the
last event you received. Surface a saved owner question and pass only the
owner's explicit reply through `factory runs answer RUN QUESTION TEXT`. Check the
addressed delivery evidence in the stream. The Runtime applies graph transitions
and schedules workers while the observer waits.

Report the terminal outcome, its evidence and any held work from the stream.
Use the [run commands](../../workflow/README.md#isolated-runs) for explicit
inspection, recovery, stop, and accepted-result verification. Export a
portable copy only when needed; it is not created or retained for every run.
