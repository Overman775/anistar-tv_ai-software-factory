# Factory integration

## Bundle and host

Select a trusted downloaded source and its pinned revision. From its `src/`
run `.factory/tooling/bin/cli install --preview`, inspect the destination and
prerequisites, then run `install`. The personal installation is `~/.factory/`;
its command is `~/.factory/bin/factory`. Never copy the source tree into a
project. Preserve unrelated user settings and files. The developer checkout's
Makefile and tests remain outside the installed bundle.

## Project-local scope

From the Git project root run `factory project init --preview`. If there is no
profile, choose an ID and use `--preview --id ID`, then `--id ID`. Review the
new `.factory/project.yaml` and every listed command input. The owner commits
those exact files, reviews the next preview, and approves its hash with
`factory project init --trust SHA256`. For an already tracked profile start
with preview; do not recreate it. A second clone attaches the same way, with
its own project data, without another engine installation. A legacy
`.factory/factory.yaml` needs controlled transition. Resolve discovery conflicts
without overwriting unowned links.

Settings live in `~/.factory/factories/current/factory.yaml`, common lessons
in that factory's `lessons/`, and per-checkout state in
`~/.factory/projects/<local-id>/`. Project lessons live in
`<checkout>/.factory/lessons/`. Inspect selected profiles and report missing
configuration before running a task. Do not invent models, commands or gates.
The host's project-scoped MCP registration is separate and requires authorization.
Do not modify shell startup, global host settings, permissions or other projects.

## Installation hooks

Each [hook card](dependencies.md#hook-card) references trusted project code.
Review the scripts alongside the source pin before rebuilding. Factory Python
runs them from a separate temporary working directory. The scripts retain the
process's filesystem permissions. Follow these write boundaries in the scripts:

| Variable | What the hook receives |
| --- | --- |
| `FACTORY_WORK_DIR` | Working directory for preparation files. It is also the script's current working directory. |
| `FACTORY_STAGE_DIR` | Candidate installation directory. Build and modify the candidate here. |
| `FACTORY_INSTALL_DIR` | Final path of the managed installation. Treat it as read-only during preparation. |
| `FACTORY_SOURCE_VERSION` and `FACTORY_SOURCE_COMMIT` | Exact target version and commit when present on the selected source. An update uses the approved target even when the card still pins an older revision. |

1. `preinstall` prepares inputs in the working directory and leaves the candidate
   directory empty.
2. Build the candidate once. The adapter normally performs the build. For a
   supported `hooks.install` override, the adapter validates the target card and
   delegates the build to the hook. The adapter owns source discovery and
   readiness checks.
3. `postinstall` receives the built candidate before inventory, local edit
   comparison and receipt creation. The launcher owns activation and writes to
   cards, manifests and project discovery links.

Keep temporary paths and installation-process variables out of the running tool
and skill. A failed hook reports the component, phase and error. See
[maintenance](maintenance.md#hook-changes-and-confirmation) for reuse, approval
and repair.

## Interpreter

Local requires Python 3.14 with venv and pip, macOS or Linux, Git and a shell.
Use the official Python instructions if the interpreter is unavailable; do not
replace system Python. The downloaded launcher selects `python3.14` on PATH or
the explicit absolute `FACTORY_SETUP_PYTHON`. `install` prepares the personal
`.venv` and pinned dependencies. Installed commands use `factory`, or the full
`~/.factory/bin/factory` in a fresh shell. Source-development `cli setup` is a
separate route, not a project installation step. Windows Local is unsupported.

## MCP

Context7 MCP is the required baseline, even before application code exists. Preserve
an existing working project-local connection; otherwise obtain the [official Context7 instructions](https://github.com/upstash/context7#installation)
and follow their MCP setup for the selected host. Choose MCP mode, not a CLI/skill
substitute; do not automatically install unrelated vendor bundles or rules. No local
server/runtime is required merely by this policy: use a supported connection method.
Verify tool discovery and a harmless public-library documentation lookup without
sending project code or secrets. Verify actual tool names rather than assuming aliases.

If authorization, host support or access is missing, continue independent installation
steps but report the required Context7 connection as pending/blocked; do not declare
full installation readiness. An explicit user exclusion is recorded as an exception.
Other MCP servers are optional: an unknown project does not require guessing them or
creating a placeholder profile. An MCP-only follow-up uses the existing installation.
Required connection availability does not automatically grant every role MCP access.

1. Identify Context7 plus any additionally selected servers and their consuming environments: coordinator,
   native workers or a particular ACP backend. Inspect existing connections first.
   A profile's `mcp` list grants tool use; it is not a package installation manifest.
2. Obtain the selected server's and host's official setup instructions at execution
   time. Local servers may need an executable/runtime; remote servers may need only
   an endpoint and authorization. Keep vendor recipes external. Unavailable sources
   block only the affected connection, not independent factory installation.
3. Configure the host's documented project scope in the selected target directory.
   A formed application or factory project profile is not required. Preserve other
   servers/settings; if project scoping is unsupported, report the connection blocked.
   Use provider authentication and secret storage, never tracked secrets.
4. Check connection/authentication and discover actual tool names in each intended
   consuming environment. Coordinator access does not prove worker or ACP access.
   Do not run write-capable business tools merely to test connectivity. If worker
   discovery requires a model call, perform it only within authorized scope or mark
   that environment NOT_RUN. Verify MCP separately in each consuming environment.
5. When real profiles exist, reconcile selected tool grants with verified names and
   host alias mappings, without widening role permissions. Without profiles, report
   host connection readiness separately; grants remain pending. MCP availability
   does not grant every role access and `enforcement: instructions` is not isolation.

Report each selected connection as ready for the verified environment, awaiting
authorization, blocked or unverified. A later task requiring an unavailable MCP
remains blocked for that capability even if the factory installation succeeded.
Project-specific SDK/server prerequisites belong to project setup; report the
dependency rather than silently expanding factory installation into app setup.

## Open Code Review

Select `ocr` for manual Code Review and Review from Implement. OCR requires Git
and can be installed before a project profile is configured.

```sh
factory integrations install ocr --dry-run --json
factory integrations install ocr --json
```

The card pins the release tag and commit. The
release manifest in the installed `engine/factory/ocr-release.json` supplies the platform
hashes. Changes to the staged `release.json` during postinstall fail preparation.
The launcher verifies the binary hash and Delegate rule output before committing
the installation. Review resolves `~/.factory/integrations/ocr/installed/ocr`
(`ocr.exe` on Windows) in the selected installation. A repeat install reuses
a matching verified copy. For distribution, include the
[upstream license](../../../licenses/open-code-review/LICENSE).

## ACP

Select `acpx` for the ACP protocol client and check the Node and package manager
prerequisites. The [adapter](../../../adapters/acpx.md) uses the shared executable
at `~/.factory/integrations/acpx/installed/node_modules/.bin/acpx` (`acpx.cmd` on
Windows).

```sh
factory integrations install acpx --json
factory integrations diagnose acpx --json
```

Installation checks the local ACPX executable and its pinned version. The owner
provides OpenCode, ZCode or another executor, its connection and provider login.
Keep `.acpxrc.json`, existing executor configuration and authorization under
their current ownership. During migration review `acpx.command` in
`factory.yaml` before approving any conflicting replacement. Keep the previous
installation available while the launcher verifies the new copy.

## Graphify

Select `graphify` to prepare the project CLI, Python environment and skill.
The card pins the `graphifyy` package version and the Git revision of its skill.
Check for `uv` on PATH. Inspect existing patches, repository hooks and corpus
settings before changing its setup.

```sh
factory integrations install graphify --json
factory integrations diagnose graphify --json
```

The install hook prepares the pinned Python environment and uses its project-local
Graphify launcher to run `install --project --platform agents` in the temporary
workspace. For this route the card's `skill.path: skills/graphify` selects the
generated agents skill. The adapter validates this path, the official repository
URL and the reviewed version and commit before preparation or reuse. The install
hook obtains the skill and references from the pinned wheel. The postinstall
hook checks those files against the reviewed upstream catalog and binds them to
the installed CLI and Python. Diagnose rejects an unsupported card even if
an existing receipt records the same values.

Under `~/.factory/integrations/graphify/installed/`, the skill is `skill/SKILL.md`,
the launcher is `bin/graphify`, and Python is `venv/bin/python`. On Windows the
launcher is `bin/graphify.cmd` and Python is `venv/Scripts/python.exe`. With
the skill visible, both host discovery links point to `installed/skill/`.
The runtime binding resolves paths from the discovered skill. Verify the
resolved launcher and Python from the consuming host. Apply
[exclusions](exclusions.md) before indexing.

## Skill discovery

`factory project init` registers standard skills in the checkout's
`.agents/skills/` and `.claude/skills/`, targeting the canonical installed
`~/.factory/factories/current/skills/NAME`. It preserves unrelated entries and
reports conflicts instead of adopting or overwriting unowned links. Check the
actual host after any reload and open the canonical skill and references. Link
existence alone does not prove an action works.

For an external skill, use the ID from its
[card](dependencies.md#git-skill-card):

```sh
factory integrations install fixture-guide --json
```

The launcher copies the selected directory at the pinned commit. The installed
copy is `~/.factory/integrations/fixture-guide/installed/SKILL.md`. Relative
references and scripts retain their paths under `installed/`.

With `skill.visible: true`, `.agents/skills/fixture-guide` and
`.claude/skills/fixture-guide` link to that same installed skill directory.
Confirm discovery in both Codex and Claude Code after any needed reload. With
`skill.visible: false`, the caller opens the canonical installed path directly.
For an internal dependency requested for `factory-pr`, use this instruction in
the project's PR instructions consumed by that skill:

> When preparing the PR description, read
> `~/.factory/integrations/fixture-guide/installed/SKILL.md` and follow its linked
> `references/version.md` relative to that file.

Keep existing user folders and links for occupied discovery names and report
the exact conflicting paths. See [maintenance](maintenance.md#skill-visibility)
for changing visibility on the same revision.
