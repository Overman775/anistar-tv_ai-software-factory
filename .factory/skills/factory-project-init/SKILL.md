---
name: factory-project-init
description: "Connect a new or existing application to the installed factory: discover project requirements and create or complete its project profile. Use for initial project setup; use factory-project-configure for later policy changes."
---

# Factory Project Init

Produce a minimal usable project profile from actual project sources. Factory
installation belongs to [Factory Install](../factory-install/SKILL.md).
Read [editing contract](../factory-project-configure/references/editing.md).
No workflow graph or valid pre-existing project profile required for discovery.

## Installed Factory Local

From the Git project root, run `factory project init --preview`. Use the
installed launcher path when it is outside PATH. Review the selected profiles,
policy, commands, inputs and discovery results. For a missing profile, ask for
the unresolved project choices in one batch. Use `--preview --id ID` to show the
minimal proposed profile and `--id ID` to create it. Use `.factory/project.yaml`
and the `current` factory for installed Local.

Present the exact project policy and command inputs for owner review. The owner
commits the reviewed files and approves the displayed policy hash with
`factory project init --trust SHA256`. Report any skill collision. Do not stage
or commit project files, approve an unreviewed hash, or change account settings.

## Source checkout profile editing

Use the requested application root, existing factory.yaml/project selection,
project instructions, documentation and real command definitions. Discover missing
paths; ask only about material choices unresolved by those sources.

Keep a valid existing profile and stable IDs. Complete the requested gaps;
repeated init does not reset settings or duplicate rules. For a new profile,
use project/project.yaml unless the project selects another supported local path.
Set factory.yaml.project relative to .factory; preserve other runtime settings.

Use [project.example.yaml](../../project/project.example.yaml) as a shape reference.
Copy only applicable entries and their required files. Replace illustrative paths,
commands and requirements with observed project values. No placeholder gates,
invented requirements or copied example confidence thresholds. Mark background
as `usage: reference` and use the default `usage: policy` for requirements.
An empty application may start with a valid project ID alone; report absent domain
requirements. Missing optional catalogs/rules/gates/decisions do not require scaffolds.

Load only needed authoring details:
- Documents/instructions: [rules](../factory-project-configure/references/rules.md).
- Checks/review obligations: [gates](../factory-project-configure/references/gates.md).
- Judgment definitions: [decisions](../../contracts/common/decisions.md).

Validate through [shared verification](../factory-project-configure/references/verification.md).
After YAML edits, load the selected profile and linked definitions through the
shared verification commands. For changes to a factory distribution, run
`make yaml` from its development checkout to check all owned YAML and contracts.
For a bounded write scope, verify the actual candidate with its linked inputs
in a disposable copy as shared verification requires.

Report selected profile, sources, changed files, verified configuration and remaining
setup. For each relevant check state executed PASS, executed failure with its
command/exit and cause, or not run with reason.
State separately profile readiness, application check results and whether live
workflow acceptance was observed.
Do not install application dependencies, start development, or create a run merely
to finish setup. Existing authorization may cover follow-up work; do not infer it.
