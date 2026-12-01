# Project checks

Read the selected profile command rules and current project command definitions.
Populate required_checks from the resolver plus task-specific acceptance checks.
Never replace missing project tools with fixtures. Commands retain exact argv, cwd,
timeout and mandatory inputs. Add exact task-specific input files (command definitions,
configuration, tests and dependencies outside task scope); never remove profile inputs.
The runner snapshots their union with task scope. Unknown applicability blocks execution.

Slice tests remain mandatory. Code Review runs the registered full checks for the
final candidate, including an applicable one-task run. Tester handles focused
checks and addressed follow-ups. Verifier reads the exact Review evidence when
Review is enabled. Early independent Judge remains available for slice-level
acceptance. Serialize shared project checks.
The profile adds requirements, never changes role permissions or verdict authority.

## Diagnose before a broad rerun


After a failure, inspect the actual error, expected behavior, test setup and
runtime assumptions. Under the existing assignment, permissions and command
reservation, use the smallest scenario that can expose the suspected cause.
A broad diagnostic run is appropriate when the failure requires suite interactions
or cannot be isolated; state that reason. Do not repeat a broad run blindly.
Route corrections to their owner through the coordinator and existing retry budgets.
After correction, rerun the selected scenario, then satisfy the applicable final
gates on the final tree. Focused success does not replace full-suite acceptance.
Use the current project's supported selectors; do not invent flags or wrappers.
Match evidence to the actual affected boundary; isolated fixtures do not establish live behavior.

For author corrections, deliver the assignment's `correction.verification_failures`
(or compact dependency result) with its immutable report_ref. An empty
`dependency_results` does not mean failure evidence is missing: inspect correction
context before adding reads. Do not add the full canonical Tester report to
`node.read`, handoff instructions or normal messages; its prose may include passing
tests. Keep the reference available for an explicitly needed forensic read. Preserve
the original report and receipts; do not rewrite them to obtain a compact handoff.
