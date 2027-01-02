# Verification

In a fresh agent shell require exit 0 and machine-readable command discovery:

```sh
factory help --json
```

Run `factory doctor`. Check the selected installation's interpreter, package,
inventory, permissions and references. Use [the installed launcher](integration.md#interpreter)
if the short name is unavailable.

## Managed integrations

Run `factory integrations diagnose ID... --json` on selected IDs. Record
each path, pin, installed version, probe result, original error and next step.

- **OCR** — verify the shared binary hash, release and Delegate rule probe.
  Failure blocks manual and Implement Review.
- **ACPX** — verify executable and version. Run `factory acpx doctor --connection NAME --json`
  for selected connections. To verify a live handshake with authorization,
  open a session on the selected backend and confirm a request and response.
  Unselected optional backends are independent.
- **Graphify** — check skill discovery, bound paths, repository hooks and
  [actual corpus exclusions](exclusions.md#verification-and-existing-graphs).
  Installation alone proves neither indexing nor hook setup.

## Hooked installs

Compare `hooks_applied` on rebuild to the approved scripts. Check reuse or
drift against [hook identities](maintenance.md#hook-changes-and-confirmation).
For Graphify set `GRAPHIFY_SKILL_FILE` to the absolute discovered `SKILL.md`
path in this checkout, keeping the host link in the path. From Bash:

```bash
(
  set -e
  . "${GRAPHIFY_SKILL_FILE%/*}/scripts/project-env.sh" || exit $?
  printf '%s\n' "$GRAPHIFY_CLI" "$GRAPHIFY_PYTHON"
  "$GRAPHIFY_CLI" --version
  "$GRAPHIFY_PYTHON" -I -B -c 'import sys; print(sys.executable)'
)
```

Check the two shared launchers and compare the **reported interpreter**
to the environment in diagnose. Use the discovered skill even if another
Graphify is on PATH.

## External skills

Run `factory integrations diagnose ID --json`. Verify the
[installed skill and relative references](integration.md#skill-discovery)
against the approved commit. For visible skills confirm discovery and reads
in both Codex and Claude Code after any reload. For internal dependencies
check the caller's read and absence of managed host links. Repeat the relevant
checks after update, repair or visibility changes.

## Configuration and host

From the checkout run `factory project init --preview`. Check tracked policy
and inputs, `trusted_local_checks`, selected profiles and discovery. Verify [Git exclusions](exclusions.md)
and actual client access separately. Report missing settings and authorization.
Check the existing project-scoped Context7 registration, then
[discovery and a public lookup per consumer](integration.md#mcp).
Authentication, model and live execution probes require explicit authorization.
