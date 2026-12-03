---
name: factory-install
description: "Install, configure, diagnose, update or recover the factory itself and its selected dependencies. Invoked by the user; independent of the application's technology stack."
---

# Factory Install

The user invokes this skill directly, including by asking an agent to read this
file from a downloaded bundle before host discovery is configured. No orchestrator,
project profile, Python or active workflow is needed for initial inventory.
Read [communication](../../contracts/common/communication.md).

## Scope

Own the factory bundle, its Python dependencies, host integration and selected
external capabilities. Do not prepare the application's SDKs, packages, builds,
generated files or domain-specific MCP servers. A target directory may be an
application checkout without making its stack an installation dependency.
Directory membership alone does not make another skill part of the factory.
Install into the selected project directory, even before application code or a
project profile exists. Keep managed integrations and MCP registration project-local.
Check system prerequisites such as ripgrep in the actual agent environment.

## Procedure

1. Determine install, diagnose, update or repair mode; source bundle/version,
   destination, OS/CPU, shell and actual agent host. Distinguish source from target;
   never copy a directory onto itself. Inspect existing files, settings, tool paths,
   versions and active runs. Inventory must not bootstrap tools or download engines.
2. Read [dependencies](references/dependencies.md). Select the host and optional
   capabilities from the request and actual configuration. Open the relevant
   official installation instructions; do not copy vendor recipes into this skill.
   Show exact missing/incompatible components, versions, destinations and changes.
   Existing user authorization applies. Ask only for missing choices or changes
   beyond that authorization; a timeout is not consent.
3. For install, follow [integration](references/integration.md) to place the owned
   bundle, prepare its interpreter and configure discovery as needed. Pass only the
   selected integration IDs to `cli integrations install ID...`. Code Review uses
   `ocr`, an ACP route uses `acpx`, and project indexing uses `graphify`. Preserve
   user settings and unrelated skills. Review any referenced
   [installation hooks](references/integration.md#installation-hooks) as trusted
   project code before a rebuild. Use [maintenance](references/maintenance.md)
   for update, repair and diagnose. If diagnosis finds Python setup missing, keep
   the inspection read-only and report the prerequisite.
4. For authorized changes, apply [exclusions](references/exclusions.md) before any
   graph build. Keep factory and project settings indexable while excluding factory
   implementation and local artifacts. Graph construction and changes to repository
   hooks require their own authorization.
5. Check the required project-local Context7 connection. Configure connections only
   when requested by the selected capabilities and authorized. An MCP-only request uses
   [MCP integration](references/integration.md#mcp) in the existing installation.
   Run [verification](references/verification.md) within the authorized write scope.
   Configuration-reading CLI commands may write diagnostic journals. For a bounded
   configuration edit use read-only loaders or an external actual-candidate copy,
   never delete existing diagnostics to hide side effects. Include command discovery
   from the agent session. Report installed, configured,
   verified and blocked capabilities separately; do not claim live checks from fixtures.

## Attach a skill from Git

- “Attach this skill from its repository for Codex and Claude Code.” Set
  `skill.visible: true` and verify both host discovery links.
- “Attach this skill as an internal dependency for factory-pr.” Set
  `skill.visible: false` and verify the caller can open the canonical installed
  skill and its references.

For either request, identify the repository, exact commit, skill directory and
integration ID. Resolve the requested revision before downloading. Prepare or read
[the card](references/dependencies.md#git-skill-card), then run
`cli integrations install ID`. Report the installed `SKILL.md` path, verified
revision and state of each host link. Follow [skill discovery](references/integration.md#skill-discovery)
and [verification](references/verification.md#external-skills).

Report actual versions, changes, checks and remaining user actions in chat. No automatic
commit, push, publication, project setup, global system upgrade or migration to current.
