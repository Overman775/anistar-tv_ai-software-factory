# Verification Rules

Read this contract in Planning, Decompose and Implement. Criteria define the
minimum promised behavior, never the maximum allowed test coverage.

## Three independent groups

- **Acceptance:** observable source requirements with stable `AC-01` IDs.
  Each selected criterion needs concrete verification and current evidence.
- **Project:** applicable mandatory static, regression, E2E, build, docs and
  other project gates. They remain mandatory even when no AC mentions them.
  Use the applicable project rules and assigned check contract; do not replace the full suite with
  the tests selected for ACs.
- **Additional:** checks discovered during exploration, testing or review.
  They may be added without a semantic plan revision. An optional check is not
  permission to ignore a regression or violated requirement that it reveals.

## Shared obligations

New non-trivial logic (branch, loop, parser, money, security, data writes, or a
new script/app) needs a meaningful test or project-appropriate self-check.
Adequate existing tests count. One check is a floor, never sufficient by count
alone. Trivial changes need no new test unless requirements/project rules demand
one; applicable mandatory commands remain. Role boundaries own test writes;
production assertions never bypass independent testing or required suites.

Preserve source/AC identities and approved meaning. No execution receipt is NOT_RUN
as a report limitation. A recorded unavailable command, timeout or interruption is
BLOCKED. Missing mandatory evidence blocks the gate; it is neither a defect nor a
waiver, and NOT_RUN is not a terminal outcome. Preserve a confirmed FAIL and all
blockers together. Do not weaken a valid failing test, hide an
open blocking defect or silently waive a project gate. Additional checks remain
allowed; classify failures with evidence. A file/hash or passed helper does not
prove semantic correctness or test adequacy. Existing authorization boundaries
for live access, golden changes, publication and installation remain in force.

During iteration choose the smallest useful checks for changed behavior and affected
consumers, including a nearby valid case and the actual interface when relevant. Broaden for
shared inputs, higher risk or uncertain impact. Before an expensive run, compare the
cumulative diff with the approved source and outstanding findings, including whether
changed instructions are usable in context. Combine compatible corrections. Resolve
command ownership early. Do not manually duplicate a check assigned to the engine.

The effective project gates and authority determine commands, scope, prerequisites,
timing and supported selectors. Where those gates allow, run expensive final checks on
a stable candidate after relevant writers finish, once per required boundary on the
ordinary path. Preserve mandatory earlier, independent and slice gates. Scoped checks
do not suppress mandatory checks. Filtered or stale evidence cannot replace a full
gate. Reuse current receipts only where permitted and reconcile uncertain execution
before another launch.

For any risk, including after graph revision, reconcile unknown writers and finish
all relevant writes, including docs, before Verify and required independent Review
on the same unchanged snapshot. Refresh affected evidence after later writes; retain
old records as history. Final integration checks every selected criterion and all
applicable mandatory project checks together on current combined bytes. Do not archive
as completed or clean active or unresolved work, including an unaccepted completed
archive request. The separate cancellation route remains available under its rules.
