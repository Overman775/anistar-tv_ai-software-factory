# Scope and modes

## Local

Capture staged and unstaged edits, tracked deletions and non-ignored
untracked additions. The base defaults to `HEAD`. Supply `base_sha` for
an accepted commit and `scope_files` to narrow to exact relative paths.
Require actual changes. Capture both sides and modes before filtering.
Even excluded paths can change the snapshot.

Only automatic self-improvement can compare against its parent's saved
files. Git still pins policy and commands.

## Branch

Pin verified base and immutable head. Keep Git objects local and checkout
at head. Review uses the merge base, classifies both sides and prepares
the permitted patch. Optional `scope_files` narrows the subject.

## PR

Use authoritative PR metadata for both commits. Read the description even
when empty, trace linked requirements and recheck head. Apply Branch rules.
Without local objects for comparison keep Review incomplete.

## Feature

Give a nonempty list of current files including intended untracked files.
Use full permitted sources with content hashes and `base_sha: null`.
A binary counts as one operation with zero lines. Use Local for old sides.

## Manifest

Use full lowercase Git IDs (40 or 64 hex digits). The [protocol](../../../tooling/factory/review/protocol/contracts.py)
binds checkout, mode, revisions and operations or files in `snapshot_id`.
`scope_hash` covers context, accepted policy, assignments, command plan
and evidence. Restart on snapshot drift.

For branch and PR the prepared patch determines `diff_sha256`. For mode
and rename evidence cite exact header pairs. Keep ambiguous additions
and deletions across secret scope withheld and Review incomplete.

## Execution

Follow the [run contract](run-contract.md). An empty input scope is invalid.
With no permitted operations after classification, report the engine's
`empty_scope` outcome and exclusions. Rule errors and open prior findings
still matter.

## Scope and grouping

Use the run's accepted `review.grouping` limits (defaults 3,000 lines and
10 files). Crossing either requires a group proposal on the main ticket.
Count the main assignment in mixed changes, tests in tests-only work and
permitted current text in feature mode.

## Accepted project policy

For branch or PR provide `project_policy` from
`cli project review-policy --revision FULL_BASE_SHA` with source `git:<base_sha>`.
Local derives policy at the captured base. Feature needs a prior accepted
snapshot matching the pinned head when Git tracks the project profile there.
Candidate edits cannot grant exemptions.
