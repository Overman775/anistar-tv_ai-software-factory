# Project configuration verification

Respect the write scope first. Source CLI commands can create
`.factory/diagnostics/journal.sqlite3`. With source write limits use read-only
`factory.project.profile_io` helpers (`configured_policy`, `material_entries`)
with bytecode disabled, or run CLI checks on a disposable external copy of
the actual candidate with the same relative inputs. Identify copy checks.
Leave target diagnostics intact. Report blocked validation.

## Load and inspect

Use the [factory environment](../../factory-install/references/integration.md#interpreter).
Inspect files even without runtime. Follow the YAML guide
(`~/.factory/engine/guides/yaml.md` or source `tooling/guides/yaml.md`).
After YAML edits run both `yaml-lint` and `yaml-contracts` when available
(`make yaml` for a development distribution). Load the actual profile
even without dev tools. Check changed document paths separately.

- Local — inspect `factory project init --preview`. Show changes to
  `trusted_local_checks` and their commands before the owner approves
  the new hash. Verify attachment before querying the changed policy.
- Source — load linked definitions via
  `.factory/tooling/bin/cli catalog --config .factory/factory.yaml --json`.
  Replace `factory` below with `.factory/tooling/bin/cli`.

## Recipient preview

From the checkout substitute the actual process, recipient, stage and paths.

```sh
factory project context --process implement --audience coordinator --scope PATH --json
factory project context --process implement --audience worker --role implementer --stage work --scope PATH --json
```

Repeat `--scope` per file. Omit only for unknown scope. Inspect delivered
content and provenance. Check the intended scenario and a relevant exclusion
when applicability changes. One preview covers only that selection.

For standalone Review save the [accepted baseline](../../../contracts/common/project-policy.md#checks-and-change-control)
from `factory project review-policy --revision FULL_BASE_SHA --json`.
Supply its snapshot to `factory project context --process code-review --audience coordinator --policy-snapshot POLICY.json --json`.

## Implement check selection

Use `factory project checks TASK.json --json`, adding `--final` for final
obligations. Supply nonempty scope and required typed `policy_decisions`.
Label fixtures. Never infer task answers. Context lists definitions.
Selection executes nothing. Require evidence for any claimed run.

## Completion evidence

Report files, IDs, changed behavior and remaining gaps. Separate profile
loading, scenario delivery, authorized project checks and live acceptance.
Setup alone needs no live run. For each check report PASS, failure with
command, exit and cause (including missing tools), or unrun with reason.
Retain earlier failures and identify unrelated ones.
