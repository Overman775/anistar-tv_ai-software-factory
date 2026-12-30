# Scope and Modes

## Local

Use `mode: local` for the working candidate, including staged or unstaged edits,
tracked deletions and non-ignored untracked additions. Supply `base_sha` to
compare against an accepted commit. The default is the current `HEAD`. Supply
`scope_files` to limit capture to exact repository-relative paths. Omit it to
discover changed paths in the checkout. At least one change must be present.

Intake identifies both sides of each operation before narrowing the requested
scope. Candidate identity includes file modes and content identifiers. The
patch and line evidence contain the sides admitted by the accepted policy.
An absent side marks an addition or deletion. A change to an excluded file can
still change `snapshot_id` under the same `HEAD`. Restart on snapshot drift.

For automatic Review inside self-improvement, read the supplied diff and old
sides relative to the parent's saved files. Git still pins project policy and
commands. A standalone local request cannot select this comparison.

## Branch

Resolve the full verified base and immutable head. Keep the checkout at that
head and make the Git objects available locally. Review uses the merge base of
those commits, classifies both sides of each operation and prepares its patch
from the permitted operations. Supply `scope_files` only to narrow the review.

## PR

Resolve both commits from authoritative GitHub PR metadata and verify the
pinned head after reading the PR. Make the Git objects available locally for
the same comparison used in Branch mode. If local objects cannot establish
the comparison, keep Review incomplete.

## Feature

Supply an explicit, nonempty list of current files, including intended
untracked files. Feature uses full permitted source files. Binary files count
as one operation and contribute zero lines. Use Local mode when the review
needs old and new sides of changes. Preserve user work during intake.

## Manifest

```json
{
  "schema_version": "5",
  "review_id": "unique id",
  "mode": "local | branch | pr | feature",
  "target": "resolved target",
  "base_sha": "full Git commit ID or null for feature",
  "head_sha": "full Git commit ID",
  "scope_files": ["sorted/relative/path.dart"],
  "snapshot_id": "sha256",
  "scope_hash": "sha256"
}
```

Every mode has a `snapshot_id`. Local mode binds the captured checkout, base,
head and changed sides. Other modes bind the checkout, mode, revisions, scope
and applicable comparison or source identities.
Use the repository's full lowercase commit IDs, 40 hex digits for SHA-1 or
64 for SHA-256.

`scope_hash` also binds the captured context, accepted policy, assignments,
planned checks and contextual evidence. The canonical field lists live in the
[review protocol](../../../tooling/factory/review/protocol/contracts.py).

Review computes `diff_sha256` from the Branch or PR patch it prepares from
pinned Git objects. Submit the immutable Git revisions and accepted policy.
The resulting patch preserves extended headers for permitted operations,
including old and new modes and rename paths. Cite both exact values for
operation evidence. Text and binary evidence keep their own contracts.
An ambiguous addition and deletion across secret scope keeps the affected
material withheld and the run incomplete.

Feature uses `base_sha: null` and records content hashes for the permitted
current files. Source drift keeps the run incomplete and invalidates feature
evidence.

## Execution

Use [the run contract](run-contract.md) to prepare exact commands and assignments.
PR description is required context, not proof. Capture it even when empty; associate
it with head_sha and read linked source tasks using project instructions.

## Scope and Grouping

If a classified candidate has no permitted operations, follow the empty-scope
outcome in the [run contract](run-contract.md). An empty input scope is invalid.

The accepted `review.grouping` in `factory.yaml` sets the limits for every mode.
The defaults are 3,000 lines and 10 files. Crossing either limit calls for a
group proposal on the main Reviewer ticket. Count only the main assignment in
a mixed change. Count test operations and their lines in a test-only change.
Feature counts the lines in the current permitted text. Resume with the
thresholds accepted by that run.

## Accepted project policy

For branch and PR, supply the accepted `project_policy` snapshot from
`cli project review-policy --revision FULL_BASE_SHA`. Its source is
`git:<base_sha>`. Local intake derives the same policy from its captured base.
Feature intake takes an explicit accepted snapshot. When Git tracks the project
profile at the pinned head, the snapshot must match that revision. Reviewer
assignments carry the accepted rules and exact scope even when the candidate
changes the project profile.
