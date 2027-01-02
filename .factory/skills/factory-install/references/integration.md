# Factory integration

## Bundle and host

From the trusted distribution's `src/` run `.factory/tooling/bin/cli install --preview`,
review and run `.factory/tooling/bin/cli install`. This prepares the personal
installation at `~/.factory/` including the pinned OCR. In a fresh shell use
`factory` or its full path `~/.factory/bin/factory`. Keep the application's
Makefile intact.

For selected managed tools or skills, review the card and hooks. Run
`factory integrations install ID --dry-run --json`, review, then omit
`--dry-run`. Check each result with `factory integrations diagnose ID --json`.

## Interpreter

Local needs macOS or Linux, a shell, Git and Python 3.14 with venv and pip.
The source launcher uses `python3.14` on PATH or absolute `FACTORY_SETUP_PYTHON`
and prepares `~/.factory/.venv`. For missing prerequisites use the
[official instructions](dependencies.md). Leave system Python alone.
`cli setup` is for source development. Windows Local is unsupported.

## Project-local scope

In each Git checkout with an initial commit run `factory project init --preview`.
For a missing profile agree on an ID, preview with `--id ID` and run
`factory project init --id ID`. Skip creation for a tracked profile.
The owner reviews and commits the exact `.factory/project.yaml` and listed
inputs. In a fresh preview, show the commands and highlight `trusted_local_checks`.
In Shared and Worktree these checks can access the user's files and network
with the user's permissions. The owner approves the reviewed hash with
`factory project init --trust SHA256`. Stop on legacy `.factory/factory.yaml`
or discovery conflicts. Each clone attaches separately to the same installation.

Keep project lessons in `.factory/lessons/`, checkout state in
`~/.factory/projects/<local-id>/`, common lessons and settings in
`~/.factory/factories/current/{lessons/,factory.yaml}`. Report missing models,
commands or gates without inventing values.

## MCP

Context7 MCP is required even before a project profile exists. Preserve a working
project connection. For setup follow the [official instructions](https://github.com/upstash/context7#installation)
in MCP mode. Verify discovery and a public library lookup without sending
project code or secrets. A CLI or skill cannot substitute. Record explicit
exclusions. Missing access or verification leaves full readiness pending while
independent work continues.

For Context7 and each additional requested server:

1. Identify consumers (coordinator, native worker, specific ACP backend).
   Inspect existing connections. Obtain official server and host instructions
   for this version. Configure only authorized project scope in the target
   directory with provider authentication and secret storage. If unsupported,
   block that connection. No placeholder profile or reinstall is needed.
2. Verify authentication and actual tool names per consumer. Avoid business
   writes. Mark untested environments `NOT_RUN`, including model probes without
   authorization. Coordinator access proves only coordinator access.
3. Match verified names and aliases to `agent_workers.*.mcp` grants without
   expanding permissions. Defer grants if profiles are missing. These lists
   authorize tools. They do not install servers or enforce isolation.

## Installation hooks

Review [hook scripts](dependencies.md#hook-card) with the approved source.
They run with Factory Python and process permissions in temporary
`FACTORY_WORK_DIR`. `FACTORY_SOURCE_VERSION` and `FACTORY_SOURCE_COMMIT`,
when present, identify the target even during updates.

`preinstall` prepares inputs in the work directory, leaving `FACTORY_STAGE_DIR`
empty. The adapter or a supported `install` override builds the candidate
there once. `postinstall` adjusts it before inventory and local edit checks.
Treat `FACTORY_INSTALL_DIR` as read-only. The launcher owns activation, cards,
manifests and links. Keep temporary paths and hook variables out of runtime.
See [confirmation](maintenance.md#hook-changes-and-confirmation).

## Open Code Review

Manual Review and Implement use the same `~/.factory/integrations/ocr/installed/ocr`
and require Git. The card pins release and commit. The engine's `factory/ocr-release.json`
supplies platform hashes. Preserve the [license](../../../licenses/open-code-review/LICENSE).

## ACP

The [adapter](../../../adapters/acpx.md) uses
`~/.factory/integrations/acpx/installed/node_modules/.bin/acpx`.
Check Node and package-manager prerequisites. The owner provides the executor,
connection and provider login. Preserve `.acpxrc.json` and executor settings.
Inspect `acpx.command` conflicts before approving migration.

## Graphify

Check `uv`, existing patches, hooks and corpus settings first. The card pins
`graphifyy` and the reviewed skill revision. Its install hook generates the
agents skill from the wheel in a temporary workspace. Keep
`skill.path: skills/graphify`, the official repository and the supported
release/commit pair. Postinstall checks upstream files and binds the skill
to the shared installation.

Under `~/.factory/integrations/graphify/installed/` the discovered skill is
`skill/SKILL.md`. Use its bound `bin/graphify` and `bin/python` launchers from
the attached checkout. [Verify paths](verification.md#hooked-installs) and
[exclusions](exclusions.md) before any authorized indexing.

## Skill discovery

Project init links standard skills under `.agents/skills/` and `.claude/skills/`
to `~/.factory/factories/current/skills/NAME`. Preserve occupied names and
report exact conflicts.

For a [Git skill](dependencies.md#git-skill-card), review ID, repository,
full commit, directory and visibility before download.
The selected directory and relative references land under
`~/.factory/integrations/ID/installed/`. With `skill.visible: true` verify
both hosts' links there. For an internal dependency set `false` and direct
the caller to the installed file. For example, in the project's PR instructions:

> Before writing the PR description, read
> `~/.factory/integrations/fixture-guide/installed/SKILL.md` and its relative
> `references/version.md`.

See [visibility changes](maintenance.md#skill-visibility).
