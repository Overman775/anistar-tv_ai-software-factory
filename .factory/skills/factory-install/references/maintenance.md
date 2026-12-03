# Update, repair and diagnosis

Use the selected project's launcher. With `--json`, read `ok` and each row in
`components`, including its ID, status, reason and next action when present.
Keep application settings, unrelated skills, user files and credentials in place.

## Diagnose

```sh
.factory/tooling/bin/cli integrations diagnose ocr acpx graphify --json
```

Pass the IDs to inspect, or omit IDs to inspect every card. Diagnose checks the
local path, installed and pinned versions, and readiness. Distinguish a ready
copy, a missing copy, a missing or damaged installed file, and an installed
version that differs from the card. For a missing copy, report that it is absent
on this machine and suggest `integrations install ID`. If the interpreter is
missing, report the setup prerequisite. Keep diagnose read-only, including
when a check fails. Setup, downloads, indexing and agent sessions require
separate operations.

Report a skill visibility mismatch with the affected host paths. For normal
OCR, ACPX and Graphify operations, use the local copy and return its result.
Report version drift through diagnose or update. If a normal operation fails,
retain its error status and report the tool and concrete cause.

## Update

```sh
.factory/tooling/bin/cli integrations update --json
```

Show the installed version, card pin and offered target for each card before
making changes. A stable pin gets stable releases. A prerelease pin can get
prereleases. Mark uninstalled components and unavailable sources in the overview
and keep offers from other sources available.

Ask the owner to approve all available updates for installed components, choose
specific updates, or skip. For “all,” use the exact target of every selected
installed component with an available update. Use a separate install request
for an uninstalled component. Repeat `--target` for each approved target. In
this example, the variables hold the exact strings from the selected overview
rows, including `@COMMIT` where returned:

```sh
.factory/tooling/bin/cli integrations update --target "ocr=$OCR_TARGET" --target "acpx=$ACPX_TARGET" --target "graphify=$GRAPHIFY_TARGET" --json
```

Pass the selected target unchanged when retrying. A newer release can appear in
the next overview. If the approved release is unavailable, report the failure
and the condition of the previous installation. Prepare and verify each selected
component before activating it and recording the new pin in its card. OCR also
checks and updates its release manifest. On a failure, verify that component's
rollback independently of the other selections. Check the previous local copy,
card and manifest against their pre-attempt states, including when the card
already differed from the copy. Report any failed rollback diagnosis and offer
repair of the restored version as a separate decision.

## Repair and local edits

Select the component that needs repair. These example commands are independent:

```sh
.factory/tooling/bin/cli integrations repair ocr --json
.factory/tooling/bin/cli integrations repair acpx --json
.factory/tooling/bin/cli integrations repair graphify --json
```

Repair checks the component and restores the exact pin in its card. Run diagnose
after the repair and report the result or the step that failed.

For update and repair, preserve local edits outside the replacement's scope.
When the command returns `confirmation_required`, show the specific
`changes` without exposing secrets. General approval to update or repair
does not authorize replacing these edits. Offer to skip or approve the listed
replacements and their backup. On explicit approval, repeat the same operation
with the component ID and returned `confirmation` digest. For example, set
`CONFIRM_TOKEN` to the approved OCR repair digest:

```sh
.factory/tooling/bin/cli integrations repair ocr --confirm "ocr=$CONFIRM_TOKEN" --json
```

Repeat approval if the listed changes or target change. Apply the same
confirmation procedure when install reports a conflicting migration edit.
Stop the active factory run before changing the integration it uses.

## Hook changes and confirmation

Diagnose, update overview and `--dry-run` leave hook code unexecuted. For a ready
installation at the pinned revision, Diagnose reports `hook_mismatch` when
the configured hook identities differ from the receipt. Compare
`installed_hooks` and `pinned_hooks` by phase, path and SHA-256.

The installation receipt records which hook scripts actually ran. Older
receipts without hook data represent installations with no hooks. A repeat
install reuses a ready copy at the same pin with matching hook identities.
Changing a configured script or its path triggers a rebuild on install.
Repair rebuilds the current pin with the current trusted scripts.

Review hook changes before submitting confirmation. Each replacement attempt
builds the candidate again, including attempts with `--confirm`. Changing a
hook's path or bytes invalidates the previous token even when the displayed
conflict files are identical. Show the new decision to the owner.

A successful rebuild with hooks reports `hooks_applied` as a map from
phase name to `{path, sha256}`. If a hook fails, report its phase and original
error. Check that the prior install, card and related manifest stayed intact.
Other selected components continue independently.

## Skill visibility

To update an external skill, use its exact approved release target. Repair
restores its installed directory from the current pin. To change only visibility,
edit `skill.visible` in the card and use install on the same revision:

```sh
.factory/tooling/bin/cli integrations install fixture-guide --json
```

Changing to `false` removes only the two discovery links that still point to
the managed directory. The canonical installed path still serves the caller.
Changing to `true` recreates the links using the verified installed copy.
If an owner has replaced a link with a folder or redirected it, keep their
entry and report the path as a conflict. A failure publishing managed links
or their ownership record rolls back the component, including its card and
manifest changes. A replacement confirmation applies to
the explicitly listed managed files and settings. Resolve user-owned discovery
name conflicts before requesting a link there.

## Bundle changes

For a bundle update, identify the current and target versions, read compatibility
notes and compare local edits before replacing owned files. Preserve existing
settings, live state and lesson scopes. Finish or stop active runs before
replacing files they use. Repeat relevant CLI, host, connection and corpus
checks after the change, and report remaining blockers and restart requirements.

## Cutover for Review and Implement

Stop the factory before replacing the bundle. Start Review and Implement with
fresh SQLite stores in the target installation. The first new run creates the
current layout. Run `cli integrations diagnose ocr --json` and verify a new run on each
entry. Keep the project configuration and owner files at their established
paths.

## Project settings and lessons

Before activating updated tooling, check existing worker groups against
[`factory.example.yaml`](../../../factory.example.yaml). Models reference a
shared adapter with `models.<alias>.adapter`. Worker roles and named profiles
select the model. The loader rejects `adapter` in worker groups or profiles and
the former `variants` and `default` keys. Update the existing settings within
the authorized scope and preserve profile IDs, model aliases and permissions.
Merge missing Teacher profile and model entries from the example. Verify
`cli lessons teacher-launch` in the installed checkout.

Seed `.factory/memory/USER.md` empty only when missing. Preserve existing owner
text and both lesson scopes on reinstall. Install factory-lessons for each
enabled host. The SQLite cache, Teacher queue and each run archive belong to
the local checkout.
