# Update, repair and diagnosis

Use `~/.factory/bin/factory` from the selected installation. For integrations
read `ok` and each `components` row, including reason and next action.
Review the selected [upstream instructions](dependencies.md) before changes.
Show affected projects and active work. Finish or stop runs using files
before replacing them. Respect admission refusals.

## Factory update

Run `factory update --preview`. Check source, target, compatibility, ownership
and local edits. Pass `--from /absolute/source` or `--from REPOSITORY@FULL_COMMIT`
for a one-off source and `--to DIRECTORY` for a separate target. Repeat the
chosen options on `factory update --expect SHA256` with the preview identity.
A fresh target starts with initial settings.

After interruption run the same installed launcher from a new shell and follow
its recovery diagnostic. For incomplete **first install** use the original
source launcher with `install --repair`. Preserve legacy data and SQLite
sidecars on storage refusal. Never delete them to force an update.

## Diagnose

`factory integrations diagnose ID... --json` checks selected IDs or, without
IDs, all cards. Keep it read-only. Distinguish missing prerequisites, absent
copy, damaged files, pin drift, hook or discovery mismatch and ready state.
Report actual paths, versions, conflicts and original tool errors. Offer install
for an absent copy. Keep downloads, repairs, indexing and sessions separate.

## Update

`factory integrations update --json` lists installed versions, pins and offers.
Stable pins get stable releases. Flag unavailable sources independently.
Use only approved targets. “All” covers installed components with an offer.
Handle first installs separately.

Repeat `--target ID=VERSION[@COMMIT]` on `factory integrations update --json`
for each exact selection. Preview with `--dry-run` first. Keep targets
unchanged on retry. A newer offer needs a new decision.

## Repair and local edits

`factory integrations repair ID --json` rebuilds the card's exact pin.
Preview before replacing. For any `confirmation_required` result, including
migration on install, show the listed `changes` without secrets. Offer skip
or explicit approval of these replacements and their backup. Only then repeat
the operation with `--confirm ID=TOKEN` using the returned `confirmation`.
Changes to the list, target or hooks require renewed approval.

Run diagnose after changes. On failure check the previous copy, card, OCR
manifest and managed links against their individual original states, even
when installed and pinned versions differed. Report rollback errors and
offer repair separately. Check each component independently.

## Hook changes and confirmation

Diagnose, update overview and dry-run do not run hooks. Compare `installed_hooks`
and `pinned_hooks` by phase, path and SHA-256 for `hook_mismatch`. Old receipts
without hook records describe no hooks. Install reuses a ready copy with the
same pin and hooks. Changed hooks or repair rebuild it.

Review scripts before confirmation. Each replacement builds again. Changed
script paths or bytes invalidate the token even for identical conflict files.
Check `hooks_applied` against the approved scripts. Report the failed phase
and original error.

## Skill visibility

To change visibility alone set `skill.visible` and repeat install at the same
revision. Verify both links when enabled. Disabling removes only owned links
still targeting this copy. Preserve and report redirected links or occupied
names. Confirm the internal skill path remains readable.

## Bundle changes

[Recheck](verification.md) affected commands, settings, host discovery,
connections and corpus. Report restart requirements and outstanding blockers.

## Project settings and lessons

Preserve [personal settings, lessons and checkout data](integration.md#project-local-scope),
project inputs, queues, archives, user files and credentials. Never seed
`USER.md`, migrate legacy state or substitute example model settings.
