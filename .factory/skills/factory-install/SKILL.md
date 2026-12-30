---
name: factory-install
description: "Install, diagnose, update or recover Factory Local and selected integrations on the owner's request."
---

# Factory Install

For a trusted downloaded source, run `SRC/.factory/tooling/bin/cli install --preview`, review the result, then run `SRC/.factory/tooling/bin/cli install`. The installed entry is `$HOME/.factory/bin/factory`. These are different layouts. Never copy the source `.factory` into a project.

Preview first, report prerequisites, exact destinations and selected changes. Respect existing authorization; ask only for missing choices. Do not edit shell startup or host permissions. Read [dependencies](references/dependencies.md), [integration](references/integration.md), [maintenance](references/maintenance.md), and [verification](references/verification.md) for the requested operation. Do not install application dependencies or configure optional integrations without authorization.

From a project root, use `factory project init --preview` and follow its precise next action. The owner reviews and commits exact policy and command inputs and approves the displayed hash before writing submissions. Existing tracked profiles do not need to be recreated. Preserve settings, project data, history and unowned discovery links. Stop on a legacy installation or collision and report the diagnostic; do not delete it.

Report installed, configured, verified and blocked capabilities separately. Do not claim client discovery or a live model run from a file check.

For a requested external Git skill, identify and review its repository, full
commit, skill directory and integration ID before download. Prepare the
[card](references/dependencies.md#git-skill-card); use `skill.visible: true`
for discovery by Codex and Claude, or `false` for an internal dependency. Run
`factory integrations install ID` and verify the canonical path and requested
host links as described in [skill discovery](references/integration.md#skill-discovery).
Review installation hooks as trusted code before rebuilding. Consult upstream
instructions for selected tools; do not invent unavailable vendor steps.
