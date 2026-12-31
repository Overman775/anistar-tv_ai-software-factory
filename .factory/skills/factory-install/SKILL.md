---
name: factory-install
description: "Install, diagnose, update or recover Factory Local and selected integrations on the owner's request."
---

# Factory Install

Inspect first. Show prerequisites, exact destinations and proposed changes.
Use existing authorization and ask only for missing choices. Preserve the
application, settings, history, credentials and unowned files. Stop on legacy
data or a collision and report the path. Leave shell startup, host permissions
and unrelated settings alone.

- **Check source settings** in a prepared source checkout using
  `.factory/.venv/bin/python -I -B` from its root. Call
  `factory.runtime.workflow_config.load_config(".factory/factory.yaml")`
  and inspect the resolved profile. Keep credentials private.
- **Install Local** on macOS or Linux. From a trusted pinned source run
  `SRC/.factory/tooling/bin/cli install --preview`, review, then `install`.
  Use the [installed launcher](references/integration.md#bundle-and-host)
  and check the [required Context7 connection](references/integration.md#mcp).
- **Attach a checkout** with `factory project init --preview` and the
  [owner's review and trust](references/integration.md#project-local-scope).
  Never copy the source `.factory` into a project.
- **Add a tool, skill or MCP connection** using the selected
  [dependencies and official sources](references/dependencies.md) and the
  relevant [integration](references/integration.md). Review hooks before use.
  Application setup and optional integrations require their own authorization.
- **Diagnose, update or repair** using [maintenance](references/maintenance.md).
  Diagnose is read-only. Review changes before applying them.

[Verify](references/verification.md) the selected capabilities. Report installed,
configured, verified and blocked separately, including pending checks and causes.
