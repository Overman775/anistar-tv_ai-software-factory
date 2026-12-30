# Verification

From the target root, after [interpreter setup](integration.md#interpreter),
verify the launcher in a fresh agent command session:

```sh
factory help --json
```

Native Windows uses `.\.factory\tooling\bin\cli.cmd`. Require exit 0 and
machine-readable command discovery from the prepared environment. Separately
check the selected bundle's file inventory, references, executable permissions
and host discovery.

## Managed integrations

Diagnose only the selected IDs. This example checks a project that selected all
three built-in integrations:

```sh
factory integrations diagnose ocr acpx graphify --json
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
factory integrations install graphify --dry-run --json
factory integrations install graphify --json
factory integrations diagnose graphify --json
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
   factory integrations install fixture-guide --json
   factory integrations diagnose fixture-guide --json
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

From a fresh shell run `factory help --json` and `factory doctor`. From the
checkout run `factory project init --preview` and inspect selected profiles,
policy, command inputs and discovery. If settings are missing or invalid,
report the exact diagnostic and correct them only within authorized scope.
Do not treat a profile preview as evidence of backend authentication or a live
run. Test actual client skill discovery separately from link existence.

Verify [exclusions](exclusions.md), selected integrations and the actual host.
Preserve unrelated host settings, paths and files. A missing optional tool is
reported independently. Model, authentication and live execution probes require
explicit authorization and are not implied by installation.
