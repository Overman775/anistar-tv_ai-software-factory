---
name: factory-meta-self-improvement
description: "Review runs, select one factory problem, verify the effect of its fix and return the checked change. Use for manual factory self-improvement."
---

# Factory self-improvement

Act as the orchestrator. Use the installed CLI from the permanent controller checkout and keep its run ID. Take the owner's scope, question and publication authority from the request.

1. Start `cli self-improvement run init --request REQUEST`. For a manual overview the CLI selects the next batch. A named run, file, previous Retro process or finding is a targeted review. Pass the tested repository, writable paths, chosen base and target branch. Use `--analysis-only` for an analysis request. Pass `--allow-capture` or `--allow-pr` only for the corresponding permission.
2. Follow `cli self-improvement run status --run RUN`. Reconcile the same dispatch and observed session after a lost response. Report the outstanding step if its worker or source is unavailable.
3. Launch the bound Retro and selection Judge in separate fresh sessions with the model, effort, adapter and instructions in each ticket. Deliver the packet only to its worker. Return the worker's report through the graph. Judge records an independent preliminary choice before reading the recommendation. Repeat using the original request ID when delivery is uncertain. If a Judge session has stopped, record the stop before binding a fresh session. The replacement makes its own preliminary choice.
4. For a selected fix, pass the recorded local task to ordinary [Factory Implement](../factory-implement/SKILL.md) in its selected workspace. Follow the child ID, author, Tester, final Judge, limits and archive. When editing the controller's own code or pinned instructions, run the controller from a separate accepted installation and point `--repository` at the candidate checkout. Capture the starting files, including local edits. Compare the same inputs before and after, check the allowed neighboring case and bind the verdict to the final candidate.

   To cancel while Implement is active, stop the child through its normal workflow first. Parent cancellation releases its outstanding finding reservation.

   If a Tester node blocks on the reproduced baseline failure, follow [Implement's test recovery](../../workflow/README.md#repair-revision-and-recovery) before editing. Get BugHunter's diagnosis on the original files, then use `workflow revise --retry-tests` to put the scoped repair before the repeated verification. Keep the original FAIL receipt for comparison. Collect after independent Judge, acceptance and archive.

   For a behavioral check, have the assigned evaluation operator queue one pinned case before starting its executor. With the Lab runner, use `--queue-only` and put its report in the approved eval report directory and pass its exact path. Reserve the exact queued report through the parent's `child` action (`reserve-trial`). Supply the target `criterion` and, for a combined sample, a distinct `control_criterion`. Use the same case, criteria and runner settings on both editions, with a shared pair budget and per-attempt limit. Start only after the grant. Settle with `trial-result` and the same report file and identifiers. Match the runner's tested edition to the child's checked files. Count all executor and companion sessions and include the evaluator's measured use. When the target failure is absent, the environment is inconclusive or the remaining budget cannot cover the comparison, report the result and stop issuing attempts.

   A broader change needs an independent example in the additional area. If that evidence is unavailable, return to the scoped candidate. The delivery covers the files and behavior supported by the accepted receipts and final Judge.

5. Return the outcome, coverage, exact diff, receipt IDs and any open owner questions. Use the delivery step with the original authority. Preserve a local handoff for a verified change when publication is unavailable. Give the next action and run ID whenever evidence is still missing.

When submitting a bound native worker's report, attach available
[provider measurements](../../workflow/usage.md) with `--usage-file FILE`.
Read cycle and Implement coverage from `status.usage` and paired trial usage
from the child. State each scope and currency separately.
