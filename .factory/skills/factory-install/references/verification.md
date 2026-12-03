# Verification

From the target root, after [interpreter setup](integration.md#interpreter),
verify the launcher in a fresh agent command session:

```sh
.factory/tooling/bin/cli help --json
```

Native Windows uses `.\.factory\tooling\bin\cli.cmd`. Require exit 0 and
machine-readable command discovery from the prepared environment. Separately
check the selected bundle's file inventory, references, executable permissions
and host discovery.

## Managed integrations

Diagnose only the selected IDs. This example checks a project that selected all
three built-in integrations:

```sh
.factory/tooling/bin/cli integrations diagnose ocr acpx graphify --json
```

Inspect each component row and record what ran, the project-local path, actual
version and card pin, and any reason and next action. After a local probe failure
include the tool name and original cause.

- **OCR.** Check the binary SHA-256, release and Delegate schema reported by the
  probe. It runs `ocr version` and `ocr delegate rule --format json -- README.md`
  in an isolated temporary Git repository. Verify that manual Code Review and
  Review from Implement use the same installed binary. Check that Git and Graphify
  exclude the local copy. A failed probe blocks Code Review.
- **ACPX.** Verify the local client executable and version. Executor availability,
  connection, provider login and live session readiness belong to separate checks.
- **Graphify.** Open the skill from the consuming host and record the actual
  project-local Graphify CLI and Python paths it uses. Verify current corpus
  settings and existing repository hooks. See [exclusions](exclusions.md).

## Hooked installs

In a disposable project with the shipped Graphify card, run:

```sh
.factory/tooling/bin/cli integrations install graphify --dry-run --json
.factory/tooling/bin/cli integrations install graphify --json
.factory/tooling/bin/cli integrations diagnose graphify --json
```

Confirm the preview leaves the installation untouched. On a rebuild, match
the paths and digests in `hooks_applied` to the card's install and postinstall
scripts. A healthy repeat install with the same pin and scripts reports
`reused`. Check the generated skill and references through the selected host.
Repeat a local CLI and Python probe from outside the project, with a competing
Graphify executable in PATH. Record which paths the skill actually used.
For the Bash probe, set `GRAPHIFY_SKILL_FILE` to the absolute `SKILL.md` path
from the project's host discovery entry:

```bash
(
  set -e
  . "${GRAPHIFY_SKILL_FILE%/*}/scripts/project-env.sh" || exit $?
  printf '%s\n' "$GRAPHIFY_CLI"
  "$GRAPHIFY_CLI" --version
  "$GRAPHIFY_PYTHON" -I -B -c 'import sys; print(sys.executable)'
)
```

Compare the resolved `GRAPHIFY_CLI` and reported Python executable with
the paths in diagnose.

Change only the bytes of a hook in the disposable copy, for example by adding
a comment. Diagnose should report `hook_mismatch` for the unchanged pin.
Inspect the old and new identities, and compare project files before and after
diagnose, the update overview and dry-run. They should leave project files
unchanged. Repair using `cli integrations repair graphify --json`; check the
reported hook identities and diagnose again. For a rejected preparation, confirm
the original error and preservation of the previous installation and pin.

## External skills

Use [the example card](dependencies.md#git-skill-card) with a real approved
source and commit. In two disposable projects, give the initial instructions as
ordinary requests to `factory-install`:

1. **“Attach this skill from its repository for Codex and Claude Code.”** Set
   `skill.visible: true` and run:

   ```sh
   .factory/tooling/bin/cli integrations install fixture-guide --json
   .factory/tooling/bin/cli integrations diagnose fixture-guide --json
   ```

   In each host, discover the skill and open its `SKILL.md` and linked reference.
   Confirm both links resolve to the expected installed directory and the files
   match the approved commit. Verify the [Git and Graphify exclusions](exclusions.md#verification-and-existing-graphs).
2. **“Attach this skill as an internal dependency for factory-pr.”** Set
   `skill.visible: false` and run the same commands. Prepare a PR description
   through `factory-pr` using the [caller instruction](integration.md#skill-discovery).
   Confirm the caller reads the expected installed `SKILL.md` and its relative
   reference from the pinned revision. Both independent discovery links should
   be absent.

Repeat the applicable reads after an approved update and a repair. In the first
project, toggle visibility from true to false and back through repeat install
at the same revision. Confirm the canonical path still works throughout and
reinstall succeeds with the source unavailable. In a disposable conflict case,
replace one discovery link with an owner folder and a marker file. Verify the
operation reports its path and preserves the folder and marker.

## Configuration and host

If an actual project profile exists, additionally validate actual configuration.
For a scope-limited configuration edit, load the candidate without CLI journal writes:

```sh
.factory/.venv/bin/python -B -c "from pathlib import Path; from factory.runtime.workflow_config import load_config; load_config(Path('.factory/factory.yaml')); print('configuration loaded')"
```

Native Windows uses the prepared `.factory\.venv\Scripts\python.exe` interpreter.
Read the selected profile/model/adapter fields needed by the request from this
loaded result; do not dump unrelated credentials. This verifies configuration
consistency, not backend availability or enforcement.

`cli workflow --config .factory/factory.yaml config` writes the diagnostic journal,
even when its main operation reads configuration. Do not run it in the target when
only factory.yaml or another bounded set of files is writable. Inspect CLI command
metadata before other validation too. For a needed journal-producing validation,
use a disposable external copy of the actual candidate, preserving its selected
profile, linked definitions, relative layout and applicable dependencies. Execute
there and label the evidence as candidate-copy validation; do not substitute a
fixture or claim a live run. Do not delete or overwrite target diagnostics, existing
caches or unrelated files to make a scope check pass. Disable Python bytecode writes
with `-B` for read-only imports.

Configuration loading requires the project profile. Report real-project readiness as
pending when the profile is absent. Do not generate a fake profile to claim project readiness.

Verify [exclusions](exclusions.md), interpreter/tool visibility and skill discovery.
Confirm the documented project installation is in effect: project files, dependency
resolution, skill discovery and MCP registration use the selected project. Do not
require every executable or package-manager cache to be physically under `.factory/`. Global-only discovery does not prove a local install. Check that no
user-wide host/PATH settings were changed; remote MCP endpoints are compatible with
local registration. Exclude local tool environments/packages from Git and Graphify.
Live native/ACP probes require authorized scope and consume quota. Verify model, authentication, permissions and resume only within the live probe scope.
Do not run app builds, full developer test suites or a production workflow as an
installation smoke check. Report three separate results: factory installed,
selected connections verified, project configured. List NOT_RUN checks honestly.
Context7 MCP is required: verify connection, discovered tools and a harmless public
library documentation lookup. Missing access/authorization remains a required pending
step, not full readiness. Other MCP not selected is not an installation failure. Report actual
connection/tool discovery per consuming environment; check worker/ACP access in the environments that consume it. Profile grants may remain pending until
the project/runtime profiles are configured.

From the intended host environment, check the system `rg` path and version,
then search for a known line. Check Git version and read the selected existing
repository without writing:

```sh
command -v rg
rg --version
rg --fixed-strings 'name: factory-install' .factory/skills/factory-install/SKILL.md
git --version
git ls-tree --name-only HEAD
```

Use the corresponding executable lookup in the current shell. If `rg` is
missing, report it as a system prerequisite and show the installation method
for that environment. For a target without a Git history, report the repository
read as pending.

For selected PR work, read a known pull request through the authenticated
GitHub tool in the intended host. If the selected channel is `gh`, verify it
with an authorized read such as `gh pr view NUMBER --repo OWNER/REPO --json number,url`.
Report the tool, repository and returned PR number.
