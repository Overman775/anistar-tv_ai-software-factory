# Workflow helpers

[Installed Implement](#isolated-runs) · [Source-development diagnostics](#source-development)

## Isolated runs

### Install and attach

Use the [personal installation](../skills/factory-install/references/integration.md#bundle-and-host).
Run `factory` from the project's attached Git checkout. If PATH lacks that
name, use `~/.factory/bin/factory`. Follow [project attachment](../skills/factory-install/references/integration.md#project-local-scope).
Review and commit the project policy and registered command inputs before
trusting their exact preview. Reapprove only reviewed changes to those inputs.

For Local, select a supported native Codex profile in
`~/.factory/factories/current/factory.yaml`. Set explicit model and effort for
each profile, including escalation targets and Reviewer/Judge defaults for
automatic Review. Confirm
`codex --version` reports `codex-cli 0.179.0` on Linux or macOS, or
`codex-cli 0.180.0` on macOS. Sign in with `codex login`.
Keep client credentials out of YAML and packets. See the [source configuration
example](../factory.example.yaml) for field names. The selected profiles,
their client and the task's actual command requirements govern admission.

### Choose the working copy

- **Shared** uses the controlling checkout with one writer. Select
  `execution.workspace: shared` in the factory YAML. Commit or set aside
  tracked changes and non-ignored untracked files before admission. To keep
  local edits, preview a Worktree and explicitly include any needed untracked
  inputs.
  Untracked or ignored files in the controlling checkout are not copied into
  an assignment by default.
- **Worktree** uses a separate managed Git copy. It can run independent task
  writers on different copies. For a clean committed source, add
  `--mode worktree` to submission. Policy, declared reads and other pinned
  Worktree inputs must be tracked in the Git base.
- **Private Worktree input** preserves the owner's staged and unstaged
  state. Review the exact preview of tracked changes, included explicit
  untracked paths and exclusions. Use `--include` for each approved
  untracked path. Ignored, credential and protected paths are forbidden.
  Stop on blocked paths. Submit the same paths and preview digest.
  Refresh approval on change. See [the macOS limitation](#propose-and-submit).

Both Local modes run under your account on macOS or Linux. Worktrees separate
edits. They share host permissions and services. The agent harness controls
agent tools. The engine runs [registered checks](#registered-local-checks) separately.
By default checks use a temporary home. Linux trusts project code and macOS
also restricts writes and network access.
An optional profile `worktree_setup` runs on macOS Local Worktree before
the author starts. Linux rejects it before reserving a copy. It is separate
from ordinary registered checks.

### Installed containers

Use only a Linux profile qualified through the installed CLI, including
recovery after the Control host stops unexpectedly. An adapter check alone cannot
establish recovery. Start from a clean committed checkout. The pinned image
must provide ACPX with only the `image-acp` connection. Keep host credentials
on the host. Omit `--after`, `--branch`, `--pr`, `--snapshot` and `--include`.

- `--mode container` selects local rootless Docker. Use the owner's Unix
  socket, systemd with cgroup v2 and a preloaded image pinned by its full
  `sha256:` ID in `execution.container.image`.
- Add `--host NAME` for the dedicated OpenSandbox profile at
  `https://127.0.0.1:8443` with an explicit CA, `execution.answer_timeout`
  and a private exchange directory outside the checkout. Select a host with
  `qualification` and no `codex_lease`. Match `execution.container.image`
  to `qualification.image` using the local image ID or a repository digest.
  Pin the full local ID separately in `qualification.image_id`.

Unsupported installed container profiles return `EXECUTION_ROUTE_UNAVAILABLE`
before provider access or request registration. Control never switches routes
automatically. After host loss, keep the reader reservation if its exit is
unconfirmed or a file transfer may have started.

### Propose and submit

[Factory Implement](../skills/factory-implement/SKILL.md) can prepare the
JSON from the owner's request. A program can use the [same intake](orchestration.md#entry).
For this read-only example, use a committed `README.md` and a reviewed
profile with `gate_files: [gates.yaml]`. Commit this example gate next to
`.factory/project.yaml`, or use the project's existing registered commands.
Preserve every applicable check.

```yaml
gates:
  - id: startup
    at: [implement.verify]
    checks:
      - id: readme-nonempty
        kind: static
        level: slice
        method: Check that the documented input exists and is nonempty.
        execution:
          argv: [test, -s, README.md]
          cwd: .
          timeout_seconds: 10
          inputs: [README.md]
```

Save the proposal file outside the checkout. The command receipt checks the
input file. Judge evaluates the cited startup section.

```json
{
  "sources": {
    "request": {
      "text": "Inspect README.md and identify the documented startup step.",
      "acceptance": [
        {"id": "AC-01", "applies_to": "global", "requirement": "Report cites the startup section", "verification": "Compare the cited section with README.md"}
      ]
    }
  },
  "tasks": {
    "inspect": {
      "slice": "startup",
      "source": "request",
      "outcome": "Identify the documented startup step",
      "reason": "Locate the usage instructions",
      "risk": "low",
      "kind": "task",
      "inquiry": "research",
      "independent_review": false,
      "scope": ["README.md"],
      "depends_on": [],
      "acceptance_ids": ["AC-01"],
      "required_checks": [
        {"id": "inspect-readme", "category": "acceptance", "kind": "observation", "criteria": ["AC-01"], "method": "Compare the cited section with README.md", "assessor": "judge"}
      ],
      "project_check_inputs": {}
    }
  },
  "nodes": [],
  "agents": {}
}
```

```sh
factory runs propose --file /path/to/proposal.json --json
factory runs submit --key REQUEST --task PROPOSAL_ID --json
factory runs watch RUN --json
```

Replace `PROPOSAL_ID` with the proposal result's ID and `RUN` with the
submission result's ID. Retry submission with the same key and inputs.
Write tasks and private Worktree starts need explicit `--accept-local-commit`
authorization. Use a tracked input for Local Worktree on macOS. The
single-writer path with an approved untracked `--include notes.md` fails
before the first question with `Target checkout is not clean`. Preserve the file
and follow the diagnostic. For tracked changes use the preview digest.

```sh
factory runs preview --task PROPOSAL_ID --mode worktree --json
factory runs submit --key REQUEST --task PROPOSAL_ID --mode worktree \
  --snapshot DIGEST --accept-local-commit --json
```

### Observe and intervene

One watch streams saved and live events. Closing it leaves Control working
while the computer remains running. With `--json`, events go to stderr and
the final cursor goes to stdout. Resume with the last received cursor.

```sh
factory runs watch RUN --after CURSOR --json
factory runs answer RUN QUESTION 'Explicit owner reply' --json
factory runs status RUN --json
factory runs logs RUN --json
factory runs recover RUN --json
factory runs stop RUN 'Owner reason' --json
```

Only the addressed task and real dependents wait for an open question.
Use its saved ID and pass the owner's answer. Read delivery evidence in
the stream. Use saved status/logs for a specific diagnostic. Live status requires the bound Control host. Repair the reported
prerequisite, then recover the affected run. Unknown effects hold the
reservation until reconciled. Stop is a request. Wait for terminal evidence
before using the same copy again.

### Verify and receive

```sh
factory runs verify RUN --json
factory runs result RUN --json
```

The engine runs registered commands and preserves their receipts. Inspect
outcome and evidence for the final contents, including the combined Worktree
tree after merges, independent Judge and any required Code Review. Verify
the accepted result before using it. Shared changes are already in the
original checkout. Worktree retains a separate result; inspect its preview
before authorizing an explicit apply:

```sh
factory runs apply RUN --key APPLY_REQUEST --preview DIGEST --json
```

Apply preserves the original HEAD and index. Stop editing affected files
during apply. On conflict, stale preview or unknown effect, inspect the
reported paths. Repeat the original key and digest for the same operation. On macOS, use
`factory runs result RUN --check ID` to request a supported registered recheck
of the applied contents. That receipt is separate from the archived acceptance.
Linux supports registered checks during execution but cannot recheck the
combined contents through this post-apply command.

### Keep and inspect an accepted result

The project registry and its accepted evidence are the operational record.
After acceptance, inspect the recorded outcome and inventory from the attached
checkout:

```sh
factory runs status RUN --json
factory runs artifacts RUN --json
factory runs report RUN NODE DISPATCH --json
factory runs logs RUN --json
factory runs usage RUN --json
```

The installed `factory runs status RUN --json` reads saved state. The
installed public launcher rejects `factory runs status RUN --live --json`
with `invalid_operation: Installed operation requires the bound Control host`.
Only source Control in its bound-host context accepts the read-only probe:

```sh
.factory/tooling/bin/cli runs status RUN --live --json
```

For remote checkouts, that probe reports fresh provider status and the last
committed Runtime observation; unavailable or unprobed Runtime fields stay
unknown. Local Worktree status includes a fresh workspace probe and its failure
diagnostic. The `live.release` field is a preview of existing authority and
evidence in the source Control response. Ordinary installed status has no
probe-created release data, and there is no `runs release` command.

For explicit portability, export one accepted result to a new directory, then
verify that copy without importing it:

```sh
factory runs export RUN --output ./portable-result --json
factory runs verify RUN --archive ./portable-result --json
```

The manifest (`kind=factory-run-export`, `format=1`) covers the accepted
receipt, relevant closed workflow and Review evidence and reachable Git
objects including tracked project policy. The live registry, queues,
receiver, temporary workspaces and local settings remain separate.
Inspect history for private content. Credential checks on new commits
cannot rule out inherited or embedded secrets. Keep private packages local.

Detached verification checks integrity and coverage with
`registry_match=not_checked`. It grants no apply authority or project
provenance. Export a single artifact by its listed logical path when enough.

```sh
factory runs export-artifact RUN LOGICAL_PATH ./evidence-copy --json
```

Use new export paths. For live verification preserve the Control store,
mandatory Review evidence and reachable Git. A portable copy supports
offline verification only. A partial export cannot restore missing records.
Keep old or mixed stores intact and reconcile each with its original
version before migrating.

## Source development

Standalone Planning, Decompose, Code Review, PR comment helpers and Retro
lifecycle commands require a prepared source checkout. Use
`.factory/tooling/bin/cli` there for authorized manual operations.
An installed launcher can expose syntax without providing the required
storage route. Report that limitation. Never copy tooling or create a
second project database to bypass it.

For [installed Implement](#isolated-runs) use the saved run address.
Control drives the graph including embedded Review. Never replay its
claim, finish, archive or cleanup transitions.

## Workspace selection

Submit from the controlling Git checkout. The default `shared` mode
uses it directly. For Local Worktree, Control allocates a slot and a
sibling checkout on a run-specific branch. See [source selection](#choose-the-working-copy)
and [container profiles](#installed-containers).

For approved manual operations `cli workflow prepare-workspace` identifies
the checkout and configuration. Linked worktrees share Git objects and refs.
Actual host permissions govern process access.

## Configuration and preparation

Pin the chosen configuration and read accepted instructions against it.

```sh
config_pin="$(.factory/tooling/bin/cli workflow config)"
.factory/tooling/bin/cli workflow read-instructions "$config_pin" roles/orchestrator.md
```

For authorized direct work, publish the graph with
`factory.runtime.graph_inputs.propose(Path.cwd(), graph)` as in the
[example](../tooling/examples/example_workflow.py). Both examples assume a
project that registers a `ui-regression` check using its own Makefile. Supply
the actual sources, paths, policy and commands of the target project. Pass the returned ID to `cli workflow validate ID`,
then `cli workflow init ID --config-pin PIN`. Wait for successful initialization
before writes. IDs from `runs propose` belong to `runs submit` only.

- **Sources.** Give each source a stable ID, `text` or a real relative
  `path`, and [acceptance](#acceptance-data-required-for-new-runs).
  Intake retains the bytes, content hash and normalized hash. Validate
  the approval tuple for plans. Pass approved `scope`, `selected_acceptance_ids`
  and any `directive` to `graph_inputs.propose_plan`. Link a published task
  set with `decomposition_run`. Resolve external prerequisites separately
  using the stop IDs from `source_stops`.
- **Tasks.** Declare slice, source, outcome, reason, risk, kind, independent
  review, exact file scope, dependencies, criteria and checks. Reconcile
  Git changes including untracked files, tests, generated files and docs.
  Separate the user's existing edits. Follow [project checks](../skills/factory-implement/references/project-checks.md)
  for `project_check_inputs`, additional dependencies and policy decisions.
- **Routing.** Prefer empty `agents` and `nodes` for automatic scheduling.
  For an explicit graph pin each logical agent's role and profile.
  Each node needs an ID, task, stage, agent, dependencies, ownership and
  resources. List mandatory project documents in `read`. Use `agent: null`
  for Verify and accept. See [writer handoff](#command-reservation-and-stage-results).

Each task ends at one accept node. Verify follows all writers.
Require registered test evidence for high risk and [independent gates](#project-transition-gates)
as applicable. A dependent task waits for predecessor acceptance.
One integration task depends on all other tasks in a batch, covers their
combined scope and rechecks the selected criteria on the integrated tree.

## Native/ACP dispatch and results

Implement Runtime drives the graph. Follow `runs watch`. Use the Ledger
directly only for authorized manual work or [recovery](orchestration.md#operator-recovery-and-diagnostic-operations).

```bash
.factory/tooling/bin/cli workflow claim write-label --ticket TICKET
# Check host capacity and use the selected adapter to start or resume.
.factory/tooling/bin/cli workflow bind write-label ACTUAL_HANDLE ACTUAL_MODEL --dispatch DISPATCH_ID
.factory/tooling/bin/cli workflow finish write-label REPORT_ID
```

Claim reserves a dispatch ID before launch. Dependencies, capacity, overlapping
ownership, shared resources and the Verify writer barrier can prevent launch.
Unknown and in-flight requests still count. Check host threads and provider
quotas. Only the parent can use native dispatch tools. Deliver the
[bound packet](#yaml-named-profiles-and-adapters), or use the stored ACP prompt.
Validate [results](../contracts/common/implement-result.md) and
[receipts](../contracts/common/check-execution.md) before acceptance.

```bash
.factory/tooling/bin/cli workflow accept accept-label
.factory/tooling/bin/cli workflow archive completed "Brief outcome"
.factory/tooling/bin/cli workflow status --json
.factory/tooling/bin/cli workflow verify-history RUN_ID --json
```

Use the direct run's terminal ID. Stop on failed verification or a mismatch.
Completion commits the final Teacher job with the terminal state.
Inspect `after_archive` in status. Dispatch a ready job once by
[event ID](../skills/factory-lessons/references/dispatch.md). Record the
outcome or blocker. Cancellation skips the job. Once all workers stop,
[clean up](../skills/factory-implement/references/shared-cleanup.md) to
verify stored bytes, remove registered working copies and release the run slot.

The Ledger uses `.factory/memory/workflow.sqlite3`. Empty databases initialize
on first use. Existing ones must match the current layout. Search reads
published rows. Inspect `closed_steps` and `closed_attempts` for final nodes
and report references. The database keeps packets, per-recipient delivery
and acknowledgement counts, full reports, checks, telemetry, attachments
and local Teacher search evidence. Only eligible production observations
enter the OTLP feed. See [usage](usage.md) for native receipts, ACPX tables
and tariff coverage.

```sh
.factory/tooling/bin/cli workflow list-artifacts RUN_ID
.factory/tooling/bin/cli workflow export-artifact RUN_ID LOGICAL_PATH NEW_FILE
```

Export a listed logical path to a new file. Check `result.output`.
To move closed history, finish cleanup and stop all writers. Copy the database
to the same relative location and run `verify-history RUN_ID`. Rebind approved
history for search on the original branch with `rebind-history RUN_ID`.
`reset-history-index` clears derived rows. The next search rebuilds them.
User instructions and lesson cards travel separately in Git.

## Repair, revision and recovery

```bash
.factory/tooling/bin/cli workflow unknown write-label "Lost transport outcome" --dispatch DISPATCH_ID
# Reconcile actual runtime/files first; evidence below must be real.
.factory/tooling/bin/cli workflow resolve write-label blocked "Observed old worker terminated" --dispatch DISPATCH_ID
.factory/tooling/bin/cli workflow retry write-label recovery "Reason" "Proof old writer stopped" --dispatch DISPATCH_ID
.factory/tooling/bin/cli workflow revise PROPOSAL_ID "Reason for technical change"
.factory/tooling/bin/cli workflow reintake PROPOSAL_ID "User changed the baseline" "Reference to actual authorization" --document docs/development.md
.factory/tooling/bin/cli workflow replace-session author "Reason" "Proof old session stopped" "Handoff summary"
```

Keep the lock file. The OS releases the lock when the holder exits.
[Reconcile](#reconcile-an-active-run) unknown dispatches before retry.
Cancellation alone cannot establish that writes stopped.

- **Technical recovery** uses `execution.retry_budgets.recovery`.
  Retry invalidates downstream results and retains prior evidence in events.
  Preserve the registered Verify receipt. For an unclear failure send
  BugHunter the symptom. Rerun Verify on the corrected candidate.
- **Confirmed defects** follow [correction routes](#correct-a-failed-assignment-or-hand-off-a-blocker).
  All repairs for a task, including integration findings, share
  `execution.max_repairs`. Never move a failure to reset a budget.
- **Revise** a quiescent run for technical changes. Preserve source, task
  and node identity and locked outcomes. Extend verification scope,
  strengthen review or reassign steps. Affected evidence is invalidated
  and kept in events. Failed nodes still require a budgeted retry.
- **Reintake** changed sources or outcomes only with real authorization
  covering those versions and selected scopes. Relock every source in
  the graph. Repeat `--document PATH` for each authorized replacement of
  an accepted workspace document. Prose and existing decision definitions
  may change. Structural policy changes require the next intake. Prior
  snapshots, evidence, counters and blocks survive. Other nodes return
  to pending.

During a run use `read-instructions - PATH...` and `read-project` for
accepted factory and project instructions. Include accepted document
snapshots in the graph. Native and ACP workers receive frozen instructions
and sources. Edits remain subject to ownership and command-input checks.
Changes to executable tooling or runtime settings require compatible tooling.

## Sequence view

Use `cli workflow diagram` for logical-agent lifelines and dispatch order.
Add `--view pydantic` for task dependencies. A task waits for every
incoming branch. With `--json` inspect `run_id` and `mermaid`. The matching
`cli decompose graph --view pydantic` shows dependencies after validation.
Use [status](#reconcile-an-active-run) for actual progress.

## ACP

Use [ACP adapter](../adapters/acpx.md). Helpers keep registry setup explicit,
pass argv without shell interpolation, materialize profile instructions, journal
create/prompt before transport and leave outcome interpretation to the parent.
Configuration/fixture checks do not establish live Codex/ZCode behavior.

For an unknown dispatch follow [resolve and finish](orchestration.md#unknown-delivery).
For a failed unbound ACP creation, reconcile it to blocked. If the task has
[technical recovery allowance](#repair-revision-and-recovery) left, replace the
session epoch with terminal proof and handoff, then retry recovery. If exhausted,
leave the task blocked. Never reuse a retired physical handle, even for the same
logical agent.

## Command reservation and stage results

Implementer owns code and tests. A writer handing off edits without
a command gate returns `stage_result: WRITES_READY`, outcome `PASS` for
that stage and `checks: []`. Reserve `project-checks` for authorized
generation with declared inputs and outputs. Registered test, build
and static commands belong to [engine Verify](#required-command-runner).
Check docs, links and examples and justify inapplicable gates.

Declare `handoff_inputs` only for a known exhaustive list of dependencies.
`[]` means none. The intermediate snapshot covers the owned task files
and those paths. A full-scope snapshot may also include them. Omission
requires the whole task scope. Final verification always covers that scope
and the required receipts.

Use canonical relative paths. Reject traversal, symlinks, hardlinks and
ownership aliases under case folding and Unicode normalization.
Terminal records are immutable. Inspect closed ACP sessions read-only.

## Externally approved plans

For an approved plan outside the canonical paths and identifying
frontmatter, inspect the actual approval, scope and plan sufficiency.
Set the source fields as in this example.

```json
{
  "kind": "approved_plan",
  "path": "external-plan.md",
  "selected_scope": "Orders screen",
  "approval_evidence": "explicit_external_hash_approval",
  "external_approval": {
    "state": "approved",
    "source_path": "external-plan.md",
    "content_sha256": "<SHA-256 of exact approved bytes>",
    "selected_scope": "Orders screen",
    "approved_by": "user",
    "evidence_ref": "<actual approval message or artifact>"
  }
}
```

The helper checks path, scope and content binding. The parent authenticates
the approval reference. Changed bytes require renewed approval before
reintake. A generic continuation leaves the old approval unchanged.
Canonical plans must pass the canonical validator.

## Initial profiles

Start at the configured author default. `validate`, `init` and `claim`
check defaults and correction lineage. Keep started identities across
revision and re-intake. Session replacement preserves the logical agent
and profile. [Escalation](router.md#named-profiles-and-escalation)
records the transfer without resetting the task budget.

## YAML: named profiles and adapters

Edit `factory.yaml`. Keep [the annotated example](../factory.example.yaml)
in sync with schema changes. It is never loaded automatically. Confirm
provider IDs, credentials and tools for the selected backend.

- Each role defines capabilities, MCP allowlist and enforcement.
  `roles/<role>.md` and `contracts/<role>.md` are fixed. Use an inline
  profile named for its role or named `profiles` with `default_profile`
  for multiple choices. Implementer profiles share one procedure.
  Verify runs without an agent.
- Profiles select a model alias. Its adapter defines harness, runner
  and ACP connection where applicable. Keep transport off profiles.
  Instruction filenames use the native harness or ACPX/Pydantic runner.
  Override `instructions` or `worker_instructions` for custom paths.
  The loader validates and freezes both files.
- Use `cli workflow config --role implementer --json` to inspect the
  default profile, alias, model ID, effort, adapter and ACP connection.
  Plain `workflow config` returns the intake pin.
- `enforcement: instructions` relies on the worker. Inherited tools
  and OS writes remain possible. Graph ownership and command reservations
  check capability declarations. Current generic adapters block `required`.

After claim use the assignment's `delivery.model_id` and `delivery.effort`.
`cli workflow packet NODE` stores and returns the full inline assignment.
It includes role, contract, worker adapter, shared and stage rules,
capabilities, project documents, locked sources, dependencies, findings,
task-scoped correction history and identities. Entries include path,
hash, reason, audience and content. Keep routing, escalation, transport
policy and coordinator guides with the parent.

For native file delivery run `cli workflow prepare-packet NODE` after claim.
Spawn a waiting worker. Bind its actual handle and model. Prepare again.
Send only the bound `bootstrap` to that worker in the shared workspace.
`--with-diagnostics` separates it from byte counts, transport units,
section sizes and largest instructions. The 12,000-byte limit covers
metadata. Both inline and file delivery require the complete packet.

Follow [worker delivery](../adapters/worker/native-packet.md).
The physical file may be outside the checkout. Local file reads do
not write the journal. Confirmation checks binding, revision, sources,
materials and exact bytes. Use host evidence for recipient and visibility.
Protected workers use private transport. Preparation never spawns agents
or generates harness registrations.

## Acceptance data (required for new runs)

Follow the [acceptance contract](../skills/factory-implement/references/acceptance-data.md).
Keep requirement checks (`category: acceptance`) distinct from project
gates (`category: project`), even when a project check has empty criteria.
Record additional checks in results. Resolve failures and blocking findings.
Observations cannot replace mandatory commands.

Graph validation checks coverage. Finish and acceptance check mapped
results and freshness. Preserve existing IDs, methods, criteria and
requirements when strengthening verification via `revise`. Recheck
affected evidence. Source changes require authorized re-intake.

## Required command runner

Use [project definitions](../skills/factory-implement/references/project-checks.md)
for each command's `execution`. Include every external input the command
reads. For example, a test might require this definition.

```json
{"argv": ["make", "test"], "cwd": ".",
 "timeout_seconds": 600, "inputs": ["Makefile"]}
```

Runtime drives registered checks. In authorized source diagnostics use
the current `verification_tickets` entry from status.

```sh
.factory/tooling/bin/cli workflow verify NODE --ticket TICKET --json
.factory/tooling/bin/cli checks results EXECUTION_ID --json
```

Verify has no worker assignment or worker report. Inspect the outcome,
receipt IDs, actual selection, logs and blockers. Follow the [command
contract](../contracts/common/check-execution.md) for assigned generation,
result fields and failures. Each receipt binds the run, dispatch, source,
definition, input files and output hash. Keep each attempt. The latest
applicable receipt governs. Logs use logical paths such as
`.factory/memory/history/<run-id>/checks/<execution-id>.log`.
Use [artifact export](#nativeacp-dispatch-and-results) for verified bytes.

Finish pending native confirmations (`pending_packet_confirmations`)
before synchronous checks. Start new delivery afterwards. Wait outside
the Ledger lock. If interrupted, [reconcile](#reconcile-an-active-run)
the original process group and confirm termination before resolving
the node. Keep unknown effects blocked. A lost reply does not justify
a new attempt. Never turn a RUNNING record into a PASS or rely on
automatic restart or cross-host recovery.

Commands must wait for their children and propagate failures. No implicit
shell, environment overrides or detached services. Inspect wrappers and
actual coverage even on exit zero. Local logs and before/after hashes
cannot prove host isolation, transient changes, external service state
or a reproducible environment. Verify live integrations in the consumer project.

### Project report contract

Use `execution.result_format` only for a physical read-only command whose
project-owned runner emits this protocol. Keep the runner and any adapter
in the project. Pin their files as inputs. A declaration grants no access.

```yaml
result_format:
  root: artifacts/checks
  suites: [bootstrap, http, database]
  tests: [http, database]
```

Every successful stage prints one line such as
`OK suite=http scope=full report=artifacts/checks/attempt/http`.
Use `FAIL` on failure. `PARTIAL PASS` requires filtered scope. Report paths
are relative to the command directory or absolute within that root.
Use fresh, real directories and files without symlinks. Each directory
holds a fresh `summary.json` like this test result. Use the actual
ISO 8601 command time for `started_at`.

```json
{"suite":"http","phase":"run","scope":"full","exit_code":0,
 "started_at":"2027-01-02T10:00:00Z","event_stream_complete":true,
 "completed_test_count":2,"skipped_test_count":0,"passed":2,"failures":0,"errors":0}
```

Declare test suites explicitly, including those inside a static check.
Test counts must balance. A full run requires positive completion and
zero skips. Put stream defects in `event_stream_issues` and assertion
diagnostics in optional `junit.xml`. Use `testcase` attributes `file`,
`line` and `column` for locations. A failed stage may provide `stage.log`.
Other stages need just the suite, phase, scope, start time and exit code.

For a test-only group, optional `aggregate: combined` requires an additional
marker and summary. Its `runs` array must contain the exact child objects
in declaration order, with matching `scope` and `status` of `passed` or
`failed` on the aggregate. Optional fields are `schema_version` and `suite`.
Current counts the validated children once. Missing, stale, contradictory,
unexpected or duplicate evidence blocks a pass. File selection requires
its own execution contract.

Only the current report declaration is supported. Start a fresh intake
with a current profile. The engine does not convert previous configurations,
runs or archives.

## Registered Local checks

In installed Local Shared and Worktree on macOS and Linux, review
`factory project init --preview` before approving the checkout. Inspect the
commands in `checks` and the IDs in `trusted_local_checks` that run with your
account's permissions. The approval hash covers the file inputs and these IDs.
Review changed policy or inputs again before starting another run.

No additional configuration is needed for ordinary registered Verify and
Review completion checks. An explicit `execution.sandbox` takes precedence.
Observations, generators, updates, commands with declared outputs, the
Factory checker and filtered Make keep their own rules.
Composite commands follow each registered stage's policy. Additional Review
checks cannot acquire local permissions by reusing a registered ID.

Direct source runs have no Local attachment. To use the developer environment
there, set the following field in the registered command's `execution`.
An [external approval](#continue-after-an-external-approval) after a failed
check remains a separate decision.

```yaml
sandbox: trusted-local
```

This runs with your account's permissions, including
access to personal files, Factory state and the network. Trust the candidate
code, scripts and dependencies before approval. The engine adds no OS sandbox.
The check receives your home, filtered absolute PATH, user and locale settings,
TMPDIR and XDG directories. Other host variables are withheld. The receipt
binds the launch environment and executable. A project that needs a particular
SDK version must verify it. Keep generated files outside pinned inputs.

Direct source execution and installed Local Shared use the project directory.
In installed Worktree each command gets a temporary copy of the candidate,
including new and ignored files, excluding `.git` and `.factory`. The engine
accepts only relative symlinks resolving inside the project. Absolute links
and links to an external SDK block preparation even in ignored directories.
Make external tools available through the local environment. The engine
reads reports before discarding the copy. This keeps build outputs out of
the next task's Git inventory. Checks must work without Git metadata or
files generated by an earlier check in its temporary directory.

For installed projects the engine verifies the active Local reservation,
approved policy and executable inputs before launch. Docker
and OpenSandbox reject this setting. A failed launch never retries with
different permissions.

### Registered macOS checks

To restrict a specific registered check on macOS, set `execution.sandbox`
to a mapping. This replaces normal installed Local execution. Direct source
checks on macOS already use a temporary home without network access or
project writes when the field is absent.

```yaml
sandbox:
  home: sdk-1
  home_links:
    .tools/sdk: sdk/1
  writable: [build, coverage]
  writable_files: [config/build.local]
  local_services: true
```

Prepare `~/.factory/check-homes/sdk-1/sdk/1` and any offline caches under
that template before admission. Use a real user-owned directory with no
group or other write access. Exclude credentials and personal settings.
Use only directories, regular files and symbolic links. Keep the template
stable while a run depends on it. Verify and Review bind receipts to file
contents, link targets, file identity, permissions and modification times.
A change to status time (`ctime`) alone triggers a new content hash and
keeps the receipt valid if the file still matches.
Each command gets a fresh home. Links point into that copy. Links,
writable paths and `refresh_input_mtime` request a private project tree
with current tracked files and pinned inputs. Declare new dependencies in `inputs`. The runner
creates empty `writable` directories and only the parents of `writable_files`.
List exact root-relative paths, including nested packages. Keep them disjoint from
inputs and the command directory's ancestors. The private tree excludes
`.git` and `.factory` directories. Pinned paths under them stop the launch.
The launcher must resolve to the same executable as in the original checkout.
The runner captures fresh reports before deleting the tree. Only the command
log and observations survive. Build products and golden comparison files
are discarded.

If checkout order makes a tool touch an unchanged input, list that file in
`execution.inputs` and set `sandbox.refresh_input_mtime: [dependencies.lock]`.
The runner updates the modification time only on the designated private
copies before command start. It preserves bytes, modes and originals.
This grants no write access. Use distinct regular files, disjoint from links
and writable paths. Missing files stop the launch. Omit this option when
the check depends on original modification times.

With a private project tree, `hide_checkout_and_home: true` denies data reads
and writes in the original checkout, the configured home and the macOS
account home. Receipts bind both the logical and resolved paths. Metadata
may remain visible. Keep launchers and dependencies outside these roots.
For Java directory checks, `writable_parents: true` grants `file-write-data`
on the immediate parent directories of `writable` entries in the copy.
This grants no permission to create siblings or modify their contents.

Use `system_info` to request individual macOS reads. List each name once.
`cpu_brand` selects `machdep.cpu.brand_string`, `cpu_count` selects `hw.ncpu`,
and `network_interfaces` selects `net.routetable.0.0.3.0` for `getifaddrs`.
The last option exposes host interface information.

Enable `local_services` only for trusted local TCP tests. With that setting,
`local_udp: true` also permits local UDP for tools such as Gradle. Both
rules cover all localhost ports, including existing listeners. Bind explicitly
to `127.0.0.1`. The host shares its local services with the check and
macOS may accept wildcard binds. The policy grants no external network
access. Processes in this sandbox can signal each other. Verify device,
signing and license requirements separately. Missing prerequisites or an
unsupported platform stop the command.

## Judge finding history

`review_findings[task_id][REV-ID]` keeps [finding history](../contracts/common/review-findings.md)
across retries, session changes, revision and re-intake. Packets include
current task findings. Resolve blocking findings on current evidence
before acceptance and completed archive.

## Context outside Implement

Planning, Decompose and standalone Code Review keep their own source gates,
staging, approvals and result formats. Their coordinators prepare a JSON assignment
with `source`, exact input/output paths, allowed writes and mandatory `read` paths:

```bash
.factory/tooling/bin/cli context --process planning --role architect --profile architect assignment.json
```

Use the process/role/profile actually selected by the owning skill. The CLI
assembles a complete packet; it does not approve the source, create an Implement
ledger, reserve capacity or spawn a worker. The coordinator checks those conditions
through its own process and the selected parent adapter before delivery.

## Correct a failed assignment or hand off a blocker

Reconcile all attempts to terminal status. Use `workflow status` for
current routes, files and source. For escalating profiles classify
[the cause](router.md#named-profiles-and-escalation). Use separate gates
for approvals and command requests.

- **Terminal worker, Judge or final Verifier report.** Follow the selected
  `repair_routes` entry's `action`. Its `node_id` and `dispatch_id` identify the
  writer. For `correct`, use them as the command target and `author_dispatch_id`.
  Use `evidence.node_id` and `evidence.dispatch_id` as `evidence_node` and
  `evidence_dispatch_id`. Same-task evidence comes from the corrected node or its
  descendant. Integration review must be current, unresolved and terminal, cover
  the predecessor writer's task and depend on the corrected work. Judge may report
  FAIL or BLOCKED with a current open finding assigned to that writer in the same
  review dispatch. Final Verifier requires terminal FAIL, a current open blocking
  finding assigned to that writer in the same review dispatch, and a confirmed
  defect with `quality` and cause `review`.
- **Engine Verify.** For a confirmed registered failure, use
  `verification_repairs[verify_node]`. The engine supplies `node_id` for the
  unique owning writer in the same task and a complete `request` with the Verify
  dispatch and generated `terminal_evidence`. Submit that request as returned.
- **Linked Code Review.** Use `review_outcomes[gate].correction_evidence` for the
  evidence node, dispatch, cause and kind. Use the current dispatch of the finished
  author who uniquely owns the affected paths as `author_dispatch_id`.

Keep a failed integration Verify receipt for diagnosis. It cannot alone authorize
correction of a predecessor author. If no admissible route is available, hold the
correction and diagnose.

In the run checkout, use the factory Python environment to register
the typed request. This example targets a failed `verify-label` with one
eligible author.

```python
import json
from pathlib import Path
from subprocess import check_output

from factory.runtime.graph_inputs import propose_correction

status = json.loads(check_output([".factory/tooling/bin/cli", "workflow", "--json", "status"]))
repair = status["result"]["verification_repairs"]["verify-label"]
assert repair["node_id"] == "write-label"
print(propose_correction(Path.cwd(), repair["request"]))
```

Replace `CORRECTION_ID` with the printed ID and keep the returned writer as the
command target.

```bash
.factory/tooling/bin/cli workflow correct write-label CORRECTION_ID
```

When a stopped task has a verified resolution, resume it with its current stop ID.

```bash
.factory/tooling/bin/cli workflow resume-task label "Verified resolution or human decision" --stop STOP_ID
```

`FAIL_CODE` and `FAIL_TEST` corrections belong to the original Implementer. Successful
WRITES_READY, source drift, unavailable tools or missing requirements cannot be
relabelled as poor model quality.

Count distinct rejected author dispatches per task/profile except
`baseline_repair`. A saved request replays the decision. Changed requests
for the same evidence pair fail. Inspect `decision` even on `ok: true`.

- `blocked` holds for resolution. `human` hands exhausted work to a person.
- `retry` keeps the profile and may reuse its session.
- `escalate` at the configured threshold moves the affected author's nodes
  in this task to a new logical ID, next profile and **new physical session**.
  Close actual backend sessions and confirm capacity. Preserve other agents
  and old handle ownership. Never restore a retired profile under a new ID.

For retry or escalation use claim/packet (Native) or claim/prepare (ACP),
bind and dispatch once. Do not also issue `retry`. One reservation spends
one repair even for `baseline_repair`. Replaying the same delivery cannot
spend twice. Preserve findings, gates, source and remaining budgets.

`resume-task` requires verified resolution, the current stop identity and source. It
atomically removes the stop and opens original work and descendants as pending.
Environment and authorized source recovery spend technical recovery; resolving a
requirement does not automatically spend a repair. It
preserves history and findings without dispatch. If either budget runs out,
retain the stop and counters. Hand off to a human. Never silently restart.
For escalating profiles, ordinary recovery cannot bypass a terminal FAIL/BLOCKED
report: use correct, followed by resume-task for a resolved blocker.

For `replace-session`, a single-task agent accepts a plain handoff string.
A multi-task agent requires one `--task-handoff TASK SUMMARY` per assigned task.
Each packet receives only its task's entry. Replacement starts a new logical epoch
without conversation memory. Preserve history and counters. Obtain proof of
backend termination separately. Keep reviewers out of author sessions.

## Continue after an external approval

In source diagnostics, check `verification_approvals` in workflow status.
Verify belongs to the engine. Use this route only for one current failure
requiring its registered `approval_action`. Every independent required check
must have a current PASS receipt. Dependent commands wait. Correct ordinary
failures first.

Quiesce assignments and commands. The coordinator sends JSON on stdin to
`cli workflow request-approval NODE --dispatch DISPATCH_ID` with the registered
`action`, the failed receipt's `execution_id`, `evidence` explaining the decision
and `files` mapping each destination to the SHA-256 of the inspected candidate
bytes, even when generated elsewhere. Respect `approval_path_regex` when set.
Only explicitly permitted destinations may extend scope.

Present the returned request ID and candidate for explicit owner approval.
Before applying, confirm the original files still match the bound snapshot.
Apply only approved bytes through the project's scoped procedure. Then call
`cli workflow resume-approved NODE REQUEST_ID APPROVAL_EVIDENCE`. The ledger
rechecks identity, scope and bytes, consumes the request and reopens verification,
review and dependents. Preserve other blockers and budgets. Claim fresh tickets.

## Audit corrections: integration and source recovery

For `SOURCE_DRIFT` use authorized re-intake, then
`resume-task TASK RESOLUTION_EVIDENCE --stop STOP_ID` on the current
`source_reintake` stop. Source and environment recovery use the recovery
budget. Preserve defect charges and original evidence.

Keep the integration packet's task/source mappings, writers and predecessor
findings. Apply [correction evidence rules](#correct-a-failed-assignment-or-hand-off-a-blocker)
and rerun dependent gates. Refresh closures on the current tree.

Keep historical roles and reports intact. Finish an active Ledger with
its matching runtime or close it explicitly before authorized new intake.

## Project transition gates

Honor applicable work, docs, Verify and review gates. Commands require
`project-checks`. Runtime derives `gate_results` from fresh evidence.
A blocked gate preserves budgets and needs [diagnosis](#correct-a-failed-assignment-or-hand-off-a-blocker).

Use [routing](router.md#select-the-team) for independent Judge review.
Judge supplies `review_checks` for selected criteria after Verify.
Apply configured Code Review and require a positive whole-task Verifier
result before final acceptance.
[Final gates](../gates/skills/implement.md#acceptance-minimum-and-additional-checks)
govern the latest candidate. Planning, Decompose and standalone Review
each retain their own validator.

## Reconcile an active run

For explicit operator reconciliation, `cli workflow status` lists
unacknowledged results, runnable nodes, acceptance
actions, dispatches, command ownership, correction routes and blockers.
`next` remains an alias. Pass the returned cursor as `--after CURSOR` to detect
an unchanged response.
A shared node blocked only with `QUEUED_CAPACITY` still has an assignment ticket.
Use it with `claim NODE --ticket TICKET` to enter the pool queue, and retry that
claim after capacity returns. Dispatch only after the claim grants a reservation.
Reconcile recorded handles and unknown dispatches before retry. Read immutable
reports with `read-report RUN NODE DISPATCH`, then acknowledge a processed result with
`ack-result NODE DISPATCH_ID`. `pause REASON` and `resume` record the user's
decision. After `archive completed SUMMARY`, follow
[Finalize](../skills/factory-implement/references/shared-finalize.md) through
verification, Teacher and cleanup.
The native adapter depends on the host coordinator for launches and wakeups.

Use `checks reconcile EXECUTION_ID` after a runner or coordinator interruption.
Use `--abandon-unstarted` only to abandon an intent with no registered owner.
The runner records intent before launch and binds the resource to the process
group or Job Object until termination. Use a new `--request` for an intentional
rerun. The original request ID returns its existing execution.

Use `expand-scope TASK PATH... --reason REASON` for additional verification
inputs under the same approved outcome. It keeps old reports and counters,
invalidates affected verification/acceptance, and updates final integration scope.
Old reports remain available for diagnosis. Correction requires current evidence.
