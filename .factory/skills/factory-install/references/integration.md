# Factory integration

## Bundle and host

Identify owned files from the selected source bundle and its documentation/version.
Install its roles, contracts, gates, workflow, own tools and factory skills with
required references/scripts/licenses and selected integration cards. Copy the
tracked ignore rules and hook scripts with the cards. Preserve existing project
settings, other skills, caches and credentials. Take the bundle files for a Lab
variant from `src/`. Prepare local copies in the target using its launcher.

## Project-local scope

Require a selected project root, which may be empty before the application is
formed. Integration cards live in `.factory/integrations/ID/integration.yaml`.
The launcher prepares the pinned copy in `.factory/integrations/ID/installed/`
and verifies it before use. Supply only the IDs selected for this project.
Register MCP in the host's supported project configuration.

Do not run global/user-wide package installs, register global MCP servers, or edit
user-wide host settings and shell PATH profiles. Existing host applications and base
interpreters may be used without changing them; this does not replace project-local
packages/configuration. If a required runtime or supported local method is absent,
report that prerequisite/blocker instead of silently installing globally.

Use the installed launcher for the selected project and its exact integration
paths. Preserve other projects and global settings. Configure connections using
the host's documented project scope and avoid duplicate registrations.
If the host cannot scope a required connection to this project, report it blocked.
If the host disables project configuration until the user trusts the directory,
explain the supported trust step and wait for the user to complete it in the host.
Do not bypass trust or change user-wide settings. Recheck the effective project
configuration after trust/reload; a file on disk or a global plugin is not proof.
A remote MCP endpoint may remain remote: its registration belongs to this project;
local scope does not require self-hosting the remote service. Use supported secret
storage without committing credentials; global registration is not a substitute.


Compare existing target files before replacing them. Preserve local changes;
show conflicts rather than overwriting. Do not use AniStar project/runtime settings
as defaults for another application. Preserve existing `factory.yaml`; for a new
configuration use the example as a schema guide. Set the shared adapters and
model aliases, then choose a model alias per worker role or profile. Remove inapplicable sample MCP grants instead of
installing the sample's application tools. Never invent project commands or gates.
Finish this step with an explicit result: selected runtime profiles configured and
validated, or pending with missing inputs listed (host, model, permissions, project
profile). Do not fill gaps with sample AniStar settings. A project profile may remain
pending while factory files are installed; neither fixture PASS nor installed files
mean the actual profiles are runnable.

Read only the selected adapter. Check actual skill discovery in the host. Where
supported, use one canonical skill copy and host discovery links; preserve existing
`.claude/skills` and other host files. Do not generate persistent role wrappers.
Merge a necessary project entrypoint into existing instructions; never replace an
existing AGENTS.md or user host configuration. Explain a required host reload.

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

Inventory Python first. If 3.14 is absent, follow the official [Python installation
instructions](https://www.python.org/downloads/) or provision it with an installed
uv. On Linux, ensure the interpreter has venv and pip support. Do not assume
Homebrew, a Python launcher, sudo or an existing PATH entry. Explain any required
user/system action and preserve system Python. Runtime installation requires
authorized scope.

For project-local uv provisioning, set `UV_PYTHON_INSTALL_DIR` to the absolute
path of the project's `.factory/.python`, run
`uv python install --no-bin --no-registry 3.14`, then locate the executable with
`uv python find --managed-python 3.14`. Use the same environment variable for both
commands and exclude `.factory/.python` from Git and indexing.

From the target root, run `.factory/tooling/bin/cli setup` on macOS/Linux or
`.\.factory\tooling\bin\cli.cmd setup` on native Windows. Setup uses
`python3.14` on macOS/Linux or `py -3.14` on Windows. For another installation,
set `FACTORY_SETUP_PYTHON` to the verified absolute Python 3.14 executable.
With the interpreter available, `setup --help` works before the venv exists.
Setup creates or refreshes the factory-owned `.factory/.venv/` and can download
the hash-locked dependencies in `tooling/requirements.txt`. Exclude the venv and
`.factory/.venv.setup.lock` from Git and indexing. Run setup again after a
requirements change. Stop active runs and preserve any misplaced data before
recreating an incompatible or relocated venv.
This setup prepares the factory interpreter. Install OCR, ACPX, Graphify and
external skills separately using `cli integrations install`.

Run factory commands from the project root. In instructions, the shorthand `cli`
means `.factory/tooling/bin/cli` on macOS/Linux or `.\.factory\tooling\bin\cli.cmd`
on native Windows, followed by the command and its arguments. Record this
convention in the project's agent entry point alongside its existing instructions.
Use project-relative paths. From a fresh agent command session, run the applicable
launcher with `help --json` and report the result for the platform tested.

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
.factory/tooling/bin/cli integrations install ocr --dry-run --json
.factory/tooling/bin/cli integrations install ocr --json
```

The card pins the release tag and commit. The
[release manifest](../../../tooling/factory/ocr-release.json) supplies the platform
hashes. Changes to the staged `release.json` during postinstall fail preparation.
The launcher verifies the binary hash and Delegate rule output before committing
the installation. Review resolves `.factory/integrations/ocr/installed/ocr`
(`ocr.exe` on Windows) relative to the selected project. A repeat install reuses
a matching verified copy. For distribution, include the
[upstream license](../../../licenses/open-code-review/LICENSE).

## ACP

Select `acpx` for the ACP protocol client and check the Node and package manager
prerequisites. The [adapter](../../../adapters/acpx.md) uses the project executable
at `.factory/integrations/acpx/installed/node_modules/.bin/acpx` (`acpx.cmd` on
Windows).

```sh
.factory/tooling/bin/cli integrations install acpx --json
.factory/tooling/bin/cli integrations diagnose acpx --json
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
.factory/tooling/bin/cli integrations install graphify --json
.factory/tooling/bin/cli integrations diagnose graphify --json
```

The install hook prepares the pinned Python environment and uses its project-local
Graphify launcher to run `install --project --platform agents` in the temporary
workspace. For this route the card's `skill.path: skills/graphify` selects the
generated agents skill. The adapter validates this path, the official repository
URL and the reviewed version and commit before preparation or reuse. The install
hook obtains the skill and references from the pinned wheel. The postinstall
hook checks those files against the reviewed upstream catalog and binds them to
the project-local CLI and Python. Diagnose rejects an unsupported card even if
an existing receipt records the same values.

Under `.factory/integrations/graphify/installed/`, the skill is `skill/SKILL.md`,
the launcher is `bin/graphify`, and Python is `venv/bin/python`. On Windows the
launcher is `bin/graphify.cmd` and Python is `venv/Scripts/python.exe`. With
the skill visible, both host discovery links point to `installed/skill/`.
The runtime binding resolves paths from the discovered skill. Verify the
resolved launcher and Python from the consuming host. Apply
[exclusions](exclusions.md) before indexing.

## Skill discovery

Install factory-owned skills under `.factory/skills/`. Keep `.agents/skills/`
and `.claude/skills/` as real directories. For each selected factory skill create
a relative link directly to `../../.factory/skills/NAME`. Preserve other skills.
When replacing a legacy `.claude/skills -> ../.agents/skills` link, first inventory
all entries and create individual Claude links to every previously visible
third-party entry at `../../.agents/skills/NAME`; do not move it. Refuse occupied
conflicting names or unavailable symlink support and report each failure separately.
Test opening a skill, its linked contract and a script from each selected host.
If Markdown resolution follows the visible link rather than the real skill path,
open the canonical `.factory/skills/NAME/...` path explicitly. Scripts resolve
their own real path before deriving roots.

For an external skill, use the ID from its
[card](dependencies.md#git-skill-card):

```sh
.factory/tooling/bin/cli integrations install fixture-guide --json
```

The launcher copies the selected directory at the pinned commit. The installed
copy is `.factory/integrations/fixture-guide/installed/SKILL.md`. Relative
references and scripts retain their paths under `installed/`.

With `skill.visible: true`, `.agents/skills/fixture-guide` and
`.claude/skills/fixture-guide` link to that same installed skill directory.
Confirm discovery in both Codex and Claude Code after any needed reload. With
`skill.visible: false`, the caller opens the canonical installed path directly.
For an internal dependency requested for `factory-pr`, use this instruction in
the project's PR instructions consumed by that skill:

> When preparing the PR description, read
> `.factory/integrations/fixture-guide/installed/SKILL.md` and follow its linked
> `references/version.md` relative to that file.

Keep existing user folders and links for occupied discovery names and report
the exact conflicting paths. See [maintenance](maintenance.md#skill-visibility)
for changing visibility on the same revision.
