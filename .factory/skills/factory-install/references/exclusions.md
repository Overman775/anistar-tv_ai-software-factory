# Git and Graphify exclusions

Installed Local keeps the engine, integrations and checkout state under
`~/.factory/` outside the project. Keep `.factory/project.yaml`, reviewed
inputs and project lessons in Git. Project init registers only exact owned
links in the local Git exclude. Preserve unowned links, ignore rules and hooks.

## Git

Inspect tracked files, symlinks and existing rules. Keep shared settings free
of secrets. Exclude credentials, machine-local overrides, caches, generated
graph output and a private `.acpxrc.json` by their actual paths. Keep a
deliberately shared portable registry visible. Avoid blanket exclusions
such as `.factory/`, `.*` or `*.lock`. Ignoring a tracked file leaves it
tracked. Report it separately.

## Source-development layout

Only for a source checkout, use the checked-in rules as the baseline.
Merge targeted fixes without replacing the application's root `.gitignore`
or user rules. Do not create a source layout for an installed project.

### Factory-local `.factory/.gitignore`

Keep source, `factory.yaml`, `project/` and shared lessons tracked. Exclude
local memory state, staging, history, environments (`.venv/`, `.python/`),
bytecode, diagnostics and tool caches. Preserve the checkout's existing policy
for owner instructions.

### Integration cards and local copies

Track `integration.yaml`, hook scripts and `.factory/integrations/.gitignore`.
The latter excludes per-component `installed/`, `.transaction-*`, `.backup-*`,
`.maintenance.lock/` and `.skill-links.json`.

## Graphify

Inspect the active corpus policy before any authorized change. Keep root
`.graphifyignore` outside `graphify-out/`. Merge one delimited block, preserving
all other bytes. List actual owned discovery aliases individually for each
host. Keep application code, tests, docs, project rules, gates, decisions and
safe shared settings eligible. Never count on child negations reopening an
excluded parent.

### Example: .graphifyignore

Adapt to observed paths. Include the source-only rules below only where
that tree exists. Add actual local artifacts independently of Git rules.

```gitignore
# BEGIN Factory Install
/graphify-out/
/.agents/skills/factory-install
/.claude/skills/factory-install
# Source development only
/.factory/tooling/
/.factory/roles/
/.factory/skills/factory-install/
/.factory/.venv/
/.factory/memory/
/.factory/**/__pycache__/
/.factory/integrations/*/installed/
# END Factory Install
```

In a source tree exclude the remaining implementation directories, each
shipped skill, local maintenance files and generated artifacts. Keep
`.factory/factory.yaml`, `.factory/project/`, cards and custom instructions
visible. Resolve contradictory patterns without removing unrelated rules.

## Verification and existing graphs

- Check representative exclusions and retained files with
  `git check-ignore -v --no-index PATH` and inspect `git ls-files` separately.
  Include a local output, a shared input and an application lockfile.
- Before building, use the installed Graphify read-only detector to verify
  actual paths. Check aliases and their targets, local data, secrets, shared
  inputs and application files. Report hidden directories skipped by the
  detector. Without a detector mark coverage unverified.
- Indexing, hook changes and refresh each require authorization. Inspect
  existing graphs for stale nodes. Before destructive rebuilds back up output,
  record and preserve corpus configuration including custom files inside
  output, and verify its contents and supported location before reuse.
  Never delete by broad glob or bypass shrink guards. Ignore rules do not
  protect files from deletion.
