# Scope and Modes

## Local

Use `mode: local` for the working candidate, including staged or unstaged edits,
tracked deletions and non-ignored untracked additions. Supply `base_sha` to
compare against an accepted commit. The default is the current `HEAD`. Supply
`scope_files` to limit capture to exact repository-relative paths. Omit it to
discover changed paths in the checkout. At least one change must be present.

Intake reads the base and the current working bytes. It captures the patch and
the old and new sides, with file modes and SHA-256 hashes for present sides.
An absent side marks an addition or deletion. Capture uses Git read operations
and temporary files. A change to candidate bytes can change `snapshot_id` even
under the same `HEAD`. Restart on snapshot drift.

## Branch

Resolve verified base and immutable head, persist exact three-dot diff:

```bash
git rev-parse {VERIFIED_BASE_REF}
git rev-parse HEAD
git diff {BASE_SHA}...{HEAD_SHA}
```

## PR

Use authoritative GitHub PR metadata/diff. Persist immutable base/head SHA,
complete diff, and exact changed paths. Truncated/collapsed diff is `NOT_RUN`.

## Feature

Resolve requested path to sorted nonempty current files. Feature mode has no
branch diff and uses current-source evidence. Include intended untracked files
in explicit feature scope and hash their current bytes. Use local mode to review
additions, deletions and edits as a patch. Preserve user work during intake.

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

Every mode has a `snapshot_id`. Local mode uses the ID of the captured checkout,
base, head, changed sides and patch. For other modes, identity binds the
checkout, mode, revisions, scope and applicable patch or source hashes.
Use the repository's full lowercase commit IDs, 40 hex digits for SHA-1 or
64 for SHA-256.

`scope_hash` also binds the captured context, accepted policy, assignments,
planned checks and contextual evidence. The canonical field lists live in the
[review protocol](../../../tooling/factory/review/protocol/contracts.py).

Branch/PR supply `diff_file` and its `diff_sha256`. The diff contains one unique
`diff --git` section per scoped path.
Preserve full extended headers, including `old mode`/`new mode` and
`rename from`/`rename to`; metadata-only sections are reviewable. Scope uses
section destination paths, including renamed destinations. Operation evidence
matches both exact mode values or old/new names from that authoritative section;
a scoped filename alone proves no operation. Changed-line and binary evidence
retain their separate rules. Incomplete/inconsistent operation pairs invalidate
the diff. A rename may also have a mode change or text hunks.
Feature requires `base_sha`, `diff_file`, `diff_sha256` null and exact
`source_sha256` keys/current bytes for every scoped file. Source drift makes
pipeline incomplete and invalidates feature evidence.

## Execution

Use [the run contract](run-contract.md) to prepare exact commands and assignments.
PR description is required context, not proof. Capture it even when empty; associate
it with head_sha and read linked source tasks using project instructions.

## Large Scope

- Zero files: stop.
- Above 400 changed lines: recommend split.
- Above 800 changed lines: recommend decomposition unless user accepts.
- Feature above 50 files or 3000 lines: ask continue/narrow.

## Accepted project policy

For branch and PR, supply the accepted `project_policy` snapshot from
`cli project review-policy --revision FULL_BASE_SHA`. Its source is
`git:<base_sha>`. Local intake derives the same policy from its captured base.
Feature intake takes an explicit accepted snapshot. When Git tracks the project
profile at the pinned head, the snapshot must match that revision. Reviewer
assignments carry the accepted rules and exact scope even when the candidate
changes the project profile.
