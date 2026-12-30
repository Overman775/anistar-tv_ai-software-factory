# Shared gates

These checks apply regardless of runner or number of agents. Source boundaries
and user-required verification outrank an economical composition.

## Transition contract

A check produces evidence; a gate decides whether a stage can finish. Project
supplements arrive as project_policy.gates. Reserve project-checks on every node
with a command gate; require its receipts before PASS. WRITES_READY cannot defer
that gate. Final verify repeats the complete required set after all writers.
Judge answers project_policy.review_criteria through review_checks; existing
independence, findings, verdict and final acceptance rules still apply.

## Source and drift

Use [source sufficiency](../../skills/factory-implement/references/execution-source-contract.md#source-sufficiency-gate)
and [material gap](../../skills/factory-implement/references/execution-source-contract.md#material-semantic-gap-gate) per
source. Use the accepted source snapshot before each writer, correction and
acceptance. Candidate file changes require current file evidence when in scope.
An authorized re-intake is required to change the acceptance baseline.
`no plan` forbids formal planning; delegated planning allows the Planning
handoff, never invented facts or missing external approvals.

## Author checks and integration

Implementer writes production code and tests. The engine executes registered verification.
The coordinator validates receipts and serializes shared commands. Tests express locked
behavior, mock dependencies rather than the subject, and cover success, failure,
boundary and no-op where applicable. Untestable code returns to its owner for an
in-scope seam. Never weaken correct tests or silently update golden baselines.

All relevant writers, including documentation, finish before the authoritative
verification snapshot. Join isolated branches before testing integrated behavior.
Check the final actual tree, not a sum of independent branch PASS reports.

## Static and project commands

Read [project checks](../../skills/factory-implement/references/project-checks.md) and selected project rules. The profile
owns commands, applicability and order; the shared contract owns evidence and acceptance.

## Test and verification evidence

Each report must match run, task, node, dispatch and source. Exact scope and
SHA-256 bytes must match the current tree after execution. Every executed check
records kind (`tests`, `static`, `docs`, `build`), cwd, exact command, integer exit
code and concise relevant output. `PASS` requires required commands to succeed;
missing/empty evidence cannot pass. A tool launch failure is `BLOCKED_TOOL_ERROR`.
A required failed check cannot be called success merely because it predates the
change; report the limitation and obtain an explicit narrowed acceptance if needed.

`FAIL_CODE` returns to code author; `FAIL_TEST` to test author; `GOLDEN_DIFF` to
user; behavioral conflict to source/planning owner; unclear cause to diagnosis.
For failure investigation use the [diagnostic sequence](../../skills/factory-implement/references/project-checks.md#diagnose-before-a-broad-rerun).
A clear failure stays with its current owner; add BugHunter only for an uncertain
cause. Check selection/completion evidence under the common check-execution contract.
Refactor retains expected values, scenarios and baselines. Mechanical test import,
setup or mock changes are allowed but cannot redefine behavior.

## Review and docs

Use one final integrated Judge for every task requiring independent review; a
multi-task integration always requires it and covers all selected source criteria.
Optional scoped reviewers contribute findings; their reports do not replace the
final source/correctness/architecture/tests/docs pass. Reviewer is a distinct
logical and physical agent from every author. Code, tests, docs and formatting
are read-only. Missing required passing tests prevent APPROVE; diagnostic review
of failed tests is allowed only when requested and never establishes acceptance.

Stable findings include severity, path/line, source, violated rule, impact and
bounded fix. Follow the [finding contract](../../contracts/common/review-findings.md)
for stable IDs, rechecks and reasoned dismissal. Check for new defects.
`RETHINK` signals a possible semantic gap; the parent decides whether it is an
in-scope technical fix or a Planning handoff.

Update affected docs/specs automatically. Small updates belong to author; broad
updates to DocWriter. Verify links, examples and described behavior. A spec is
not rewritten to justify buggy code. The approved snapshot remains fixed. If no
update is needed, record why. After any correction refresh affected test/static,
docs and review evidence against final bytes before acceptance.

## Limits and continuation

Use `execution.max_repairs` for the shared task repair budget and the separate
`execution.retry_budgets.recovery` for technical recovery.
Reserve a repair only for a confirmed defect with authorized owner and current
evidence; debit occurs on reservation, not correction decision. Preserve budgets
across causes, profiles, sessions and graph revisions. Replaying the same decision
or delivery is idempotent. Preserve findings, dependencies and independent gates.
Do not count silence, polling or mere unavailable optional capabilities as a
failure. On exhaustion preserve resumable work and report the exact cause.

## Acceptance minimum and additional checks

Apply [the shared acceptance contract](../common/verification-rules.md).
The source AC registry is a mandatory minimum, not an exhaustive test inventory.
All gates in this file remain applicable independently of AC coverage. Populate
required_checks with both concrete acceptance scenarios and applicable project gates.
Implementer may add negative, boundary and regression tests. The coordinator may schedule additional registered diagnostics
without changing agreed behavior. Classify and resolve discovered failures; optional
execution never makes a blocking product defect optional. Unknown/incomplete mandatory
results block acceptance. Independent review checks semantic coverage and the actual
meaning of reported evidence, including test selection and final integration.
