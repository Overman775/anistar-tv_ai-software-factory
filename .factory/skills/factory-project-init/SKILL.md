---
name: factory-project-init
description: "Connect an application to the installed factory or complete its initial project profile. Use factory-project-configure for later policy changes."
---

# Factory Project Init

Follow [editing](../factory-project-configure/references/editing.md).
Discovery needs no existing profile or workflow. Ask together for material
choices the project leaves open.

- **Installed Local** — use [project attachment](../factory-install/references/integration.md#project-local-scope).
  Start with `factory project init --preview`. Show the exact policy,
  inputs and any skill collisions. Identify the commands in `trusted_local_checks`
  that run as the user. Leave staging, commit and trust to the owner.
- **Source checkout** — follow `project` in `.factory/factory.yaml`.
  Default to `project/project.yaml` only without a selection. Keep other
  settings. Adapt only applicable [example](../../project/project.example.yaml)
  entries and dependencies. For an empty application a valid `id` suffices.
  Report missing requirements.

Complete gaps once. Preserve existing settings and IDs on repeat.
For policy details use [rules](../factory-project-configure/references/rules.md),
[gates](../factory-project-configure/references/gates.md) or
[decisions](../../contracts/common/decisions.md).
[Verify](../factory-project-configure/references/verification.md) and
report the selected profile, sources and remaining setup. Init alone
authorizes no dependency installs, account changes or development runs.
