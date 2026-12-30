---
name: factory-meta-self-improvement
description: "Review runs and verify a selected factory fix or an authorized series of compatible fixes. Use for manual factory self-improvement."
---

# Factory self-improvement

Act as the orchestrator. Use the installed CLI from the permanent controller checkout and keep its run ID. Take the owner's scope, question and publication authority from the request.

## Authorized series

Before starting children, establish the owner's authority, sources, scope and bounded
acceptance for the whole series. Use available Retro reports directly. For new
analyses run `--analysis-only` for each requested source and collect its report.
Analysis-only ends before selection and preserves the general cursor. It grants no
authority to select, change finding state or implement. Normal selecting runs retain
their independent Judge and per-run gates.

Compare the reports and primary evidence. Deduplicate compatible findings while
retaining every source and distinct effect. Check existing work and live reservations.
Do not duplicate an active child or consume findings silently. Resolve conflicting
scope, missing authority or evidence before dependent work. Separate genuinely
incompatible requirements or scopes.

Pin one shared base and preserve prior authorized changes. Give the combined bounded
source to ordinary [Factory Implement](../factory-implement/SKILL.md) as one
`single_task`. For each defect, reproduce the failure on the base and require the
same check to pass on the candidate. The neighboring allowed case must pass on both.
Follow normal reservations, incident rules, correction budgets and acceptance. On the
ordinary path the engine runs one registered full checker and one independent Review
covers the complete final diff on that same version. If the candidate changes,
refresh both and any other affected evidence under the normal gates. Return one
combined local result. Do not publish or install without the owner's authority.

## Single selecting run

1. Start `cli self-improvement run init --request KEY`. A manual overview selects
   the next batch. A named run, file, previous Retro process or finding selects a
   targeted review. Pass the tested repository, writable paths and target branch.
   Supply the approved commit hash for `--base`. Use `--analysis-only` for analysis.
   Pass `--allow-capture` or `--allow-pr` only with the corresponding permission.
2. Follow `cli self-improvement run status --run RUN`. Give each transition its own
   stable `--request KEY`. After a lost response reconcile the same dispatch and
   observed session. Retry that operation with its original key. Report the
   outstanding step if its worker or source is unavailable.
3. For each new assignment, `claim` first. On `spawn` launch a fresh session with
   the ticket's model, effort, adapter and instructions. Use
   `bind --dispatch ID --handle SESSION --request KEY` before requesting
   `packet --dispatch ID --handle SESSION`. Deliver the packet only to that worker.
   Return Retro's report through the graph. For `--analysis-only`, stop before
   selection. The independent selection Judge records a preliminary choice before
   reading the recommendation. If a Judge session has stopped, record the stop
   before binding a fresh session. The replacement makes its own preliminary choice.
4. For a selected fix, follow ordinary [Factory Implement](../factory-implement/SKILL.md)
   in the selected shared checkout. When editing the controller's code or pinned
   instructions, use a separate accepted controller and point `--repository` at
   the candidate. Use `cli self-improvement run child --run RUN --request KEY --payload FILE`
   for each operation. Set the JSON `action` as follows.

   - `prepare` captures starting bytes including local edits. Supply the approved `files`,
     `case_check`, `control_check` and `verification` (`command` or `behavior`).
     Keep the exact scope. With automatic Review, Judge, Review and delivery compare
     against these files, including absence and executable mode. A repair can return
     a file exactly to HEAD. Manual Review requires the starting files to match Git.
   - `start` takes the `proposal` ID from `factory.runtime.graph_inputs.propose(repository, graph)`.
     Use `child.task` from `prepare` as the sole `local_task` in `single_task` mode
     with the exact approved scope and independent review. Use `project_check_inputs: {}`
     for registered checks or map their IDs to extra input paths. In `required_checks`,
     cover each acceptance ID with a task-specific check. For example, use an
     observation with its own ID and `assessor: judge` to compare both outcomes
     before and after the fix. Place the Judge after Verify. Leave registered
     command IDs out of `required_checks` during proposal.
     Include `project-checks` in every Verify node's `resources`. For baseline
     Verify, set `required_check_ids` to the case, control and all checks required
     alongside them. Keep one full Verify after all writers.
     The parent starts the workflow under its pinned policy. Do not submit a
     second run.
   - `predict` records the active Implementer's `dispatch`,
     `handle` and `expectation` after the baseline pair and the edit, before
     testing that candidate. Repeat for each changed candidate.
   - Bind final Judge approval to the tested files. After acceptance and archive,
     `collect` takes four receipt IDs
     (`baseline`, `candidate`, `original_control`, `candidate_control`) for the
     same checks and fixed inputs.

   To cancel while Implement is active, stop the child through its normal workflow first. Parent cancellation releases its outstanding finding reservation.

   If baseline Verify fails, keep the original receipt. Route a clear defect to its author and send only an unclear symptom to BugHunter. After the repair, rerun the registered checks under the child's limits.

   For a confirmed defect before the first author, use `workflow revise` only
   when justified within the task. Preserve every node's ID, task and stage,
   including the failed Verify. Keep the original checks and receipts. Update
   `depends_on` so the author precedes the original pair and full Verify.
   Add a substantive obligation, such as an independent Judge observation comparing
   the original failure and passing control with the same candidate checks.
   Reordering alone does not unblock failed Verify. Before writing, verify that
   status shows the affected verification invalidated. Retain the blocker if
   revision is unavailable or unjustified. Never charge a later author for baseline
   evidence. For an existing author, follow the engine's correction route.

   For a behavioral check, have the assigned evaluation operator queue one pinned case before starting its executor. With the Lab runner, use `--queue-only` and put its report in the approved eval report directory and pass its exact path. Reserve the exact queued report through the parent's `child` action (`reserve-trial`). Supply the target `criterion` and, for a combined sample, a distinct `control_criterion`. Use the same case, criteria and runner settings on both editions, with a shared pair budget and per-attempt limit. Start only after the grant. Settle with `trial-result` and the same report file and identifiers. Match the runner's tested edition to the child's checked files. Count all executor and companion sessions and include the evaluator's measured use. When the target failure is absent, the environment is inconclusive or the remaining budget cannot cover the comparison, report the result and stop issuing attempts.

   A broader change needs an independent example in the additional area. If that evidence is unavailable, return to the scoped candidate. The delivery covers the files and behavior supported by the accepted receipts and final Judge.

5. For a verified local handoff, run
   `cli self-improvement run delivery --run RUN --request KEY --payload FILE`
   with `{"action":"local"}`. Use `{"action":"publish"}` only with explicit
   publication authority. Preserve the local handoff when publication is unavailable.
   Return the outcome, coverage, exact diff, receipt IDs and any open owner
   questions. Give the next action and run ID whenever evidence is still missing.

When submitting a bound native worker's report, attach available
[provider measurements](../../workflow/usage.md) with `--usage-file FILE`.
Read cycle and Implement coverage from `status.usage` and paired trial usage
from the child. State each scope and currency separately.
