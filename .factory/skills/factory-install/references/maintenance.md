# Update, repair and diagnosis

Diagnosis inventories without mutating installed settings. Verify command discovery
through the launcher. Inspect external doctor commands for side effects before invoking. Distinguish missing executable, wrong PATH/interpreter, incompatible
version, authentication failure, quota and unavailable host capability.

Repair the failing component only; retain working compatible dependencies. Repeating
an unchanged failing installer is not repair. Continue independent authorized work
while an interactive login/trust step waits for the user. Never request secrets in chat.

For update, identify current and target bundle/dependency versions and local edits.
Read upstream compatibility notes; do not substitute arbitrary latest. Finish/stop
active runs before replacing files they use. Existing ledgers do not hot reload or
migrate automatically. Compare the previous bundle, local copy and candidate when
available; if the baseline is unavailable, report uncertainty and preserve edits.

Preserve project settings, runtime profiles, host config, unrelated skills and
credentials. Never copy live state or virtualenv from another machine. Back up
replaced owned files/settings; remove obsolete owned files only after checking
local changes. Preserve a partial result and recovery instructions if a step fails.
No automatic updater or transactional rollback is claimed.

Repeat relevant verification after changes: CLI discovery and configuration validation for factory/Python changes,
host discovery after skill wiring, selected transport after adapter/client changes,
corpus checks after ignore changes. Newly excluded components are not silently
reinstalled. Report actual versions, remaining blockers and restart requirements.

For Code Review, run `cli ocr diagnose --json` to check the selected project's
local executable. Use `cli ocr install --json` to repair it or apply a pin from
the accepted new factory bundle. Inspect the exact version, platform hash
and schema in [the release manifest](../../../tooling/factory/ocr-release.json).
An unavailable release, wrong hash or readiness failure aborts before replacing
an existing binary. Record that blocker for the new release. Update the release
pin separately from rules and project configuration.

## Cutover for Review and Implement

Stop the factory before replacing the bundle. Start Review and Implement with
fresh SQLite stores in the target installation. The first new run creates the
current layout. Run `cli ocr diagnose --json` and verify a new run on each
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
