# Project policy

Match commands to the checkout before use.

- Attached project (`.factory/project.yaml`) — use `factory`
  (`~/.factory/bin/factory` if absent from PATH).
- Prepared source checkout (`.factory/factory.yaml`) — replace `factory`
  with `.factory/tooling/bin/cli`. The source config selects the project.

Report missing setup. Profiles add rules, checks and review criteria.
They grant no roles, tools, transitions or permissions.

## Documents and task-specific reading

Before intake or dependent work run
`factory project context --process PROCESS --audience coordinator --scope PATH`.
Repeat `--scope` for affected paths. An unknown scope includes conditional
rules. Resolve it before writes or checks. Save the result. Read selected
documents in full. An index alone is insufficient.

Resolve `rules.coordinator` and `rules.worker` separately. Only worker
rules allow `for.roles`. For shared material use distinct rule IDs.
Reference documents by
ID, never category. Preserve every matching rule and selector even when
the packet includes identical content once. Apply `usage: policy` by default
and `usage: reference` as background within each selector.

Use [discovery](code-discovery.md) for task-specific specs, ADRs and
business context. Record selection reasons and exact paths in the assignment
read list. Extra reads and gate selectors cannot replace required reading.
Resolve missing context before dependent work.

## Transition gates

Use the profile loader. Specify local gates inline or via explicit
`gate_files`, decisions inline or via `decision_files`. Never mix forms
within either set. Use paths (`*` within directories, `**` across them)
or explicit `path_regex`. No directory scans, callbacks or remote includes.

- `implement.work`, `implement.docs` and `implement.verify` select checks.
  A writer with a command gate needs the reservation and passing receipt before finish.
  `WRITES_READY` grants no waiver.
- `implement.review` and `code-review.complete` select criteria.
  Commands at `code-review.complete` belong to its pinned plan.
- Keep core and skill publication gates, budgets and correction ownership.

## Checks and change control

Use `factory project checks TASK.json [--final]` for project checks.
Include final checks on the sole task or last integration. Add acceptance
checks separately. Preserve mandatory commands, order and minimum inputs,
adding files read outside scope. Apply [Decisions](decisions.md) to
`policy_decisions`. Unknown never means false.

In Implement use captured policy, instructions and reading including
AGENTS.md. Inspect later artifacts and compare current changes or deletions
against that baseline. Authorized re-intake can refresh accepted prose and
decision definitions. Structural changes wait for the next intake.

Standalone Review pins `project_policy` before computing `scope_hash`.
Use `factory project --workspace ROOT review-policy --revision FULL_BASE_SHA`
on the accepted base. Branch and PR use `base_sha`. Feature needs a prior
accepted snapshot and provenance. Missing baseline blocks review. Never let
a candidate waive checks or verify its own runtime with candidate tools.
