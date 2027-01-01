# Assigned check execution

The coordinator runs a scheduled Verify with `workflow verify NODE --ticket TICKET`.
The engine reserves project checks, runs registered commands and retains their
receipts. Its result records the outcome, receipt IDs and blockers. Read the
original command result with `checks results EXECUTION_ID`. Judge inspects the
current receipts and assesses the criteria independently.

An assigned writer can run registered generation within its capability and
ownership using `checks run NODE CHECK_ID --request REQUEST_ID --dispatch DISPATCH_ID`.
Use the returned receipt ID in `prepare-report` or copy the returned check result
unchanged into the draft. Choose one. CLI `ok: true` confirms the result was saved.
Inspect `result.result` for the command outcome.

Keep the existing command session while it runs. Reuse the request ID after
lost output and reconcile process ownership before releasing the resource.
An intentional writer command rerun uses a new request ID. The coordinator
uses current receipts for correction or recovery. Changed inputs invalidate
evidence. Full high-risk Verify requires a current passing test receipt.

Required commands need an
`execution` definition before intake. `argv` is an argument array (no implicit
shell), `cwd` is workspace-relative, timeout is a positive integer in seconds
(up to 86400). Optional `inputs` lists exact additional files to hash, including
test sources, wrappers, package locks and command definitions outside task scope.
Use an exact test identity/scenario and expected effect in `method`; a suite's
name alone is not proof of meaningful coverage. The runner checks actual execution
and captures logs. The engine checks selection, completion, declared inputs and evidence integrity.
Judge inspects assertions when independent review is required. Register all applicable
mandatory project commands in `required_checks`; additional results cannot replace them.

For registered macOS checks, preserve the profile's
[`execution.sandbox`](../../workflow/README.md#registered-macos-checks)
exactly. Only the project profile can grant these capabilities.

The runner records exact selection, available counts and completion evidence
for selected tests. Missing or empty selection, incomplete execution and late
runner errors block the check. A filtered receipt cannot satisfy a full-suite
gate. The original receipt retains the command, tested bytes, output log and
execution result.

An observation uses `kind: observation`, `result: PASS`, and evidence such as
screenshots and comparison notes; never invent a shell command for visual review.
Copy the assigned observation ID, category, kind, assessor, criteria and method exactly.
For a required durable-handoff observation, inspect the actual retained author
report and its source as specified in the assigned method. Cite its run, node,
dispatch and fields and the concrete facts checked. An absent fact is not an
unknown, and neither means a check was NOT_RUN. Return missing or ambiguous facts
to the coordinator; do not pass the observation on a source document alone.
Observations do not replace mandatory project test/static/build commands.
A full `verify` supplies the task's required read-only checks. A focused engine verification node with `required_check_ids` supplies only its selected checks.
Slice tasks declare local behavior/regression gates; final integration declares
the full project test/build/static set and runs through Verify before independent review. Never silently drop an existing required check. Current conservative
source/file snapshots and later-write invalidation apply to all its results.
For a multi-task run, integration rechecks all selected criteria on final files,
including joint behavior. References to another source use `source-id:AC-01` in
the integration task; source-local AC identities remain unchanged.

The engine retains failed command receipts and their links to the correction.
Judge reports independently assessed defects under the [review findings
contract](review-findings.md). The coordinator resolves technical blockers and
confirms command cessation before retry. Command receipts cover the declared
inputs and recorded environment.

The receipt's `environment.factory_python` records the Factory interpreter.
Older receipts use `environment.python` for the same fact.
When a Python check reports its own interpreter from the process running the
check, that process can emit one line beginning with `FACTORY_CHECK_RUNTIME `
followed by a JSON object with `python` (version) and `executable` (path).
The CLI preserves that record as `reported_runtime` in the command result for
that physical stage. Missing, malformed or repeated reports leave the check's
runtime unknown. The field records what the check reported.

An assigned check may declare registered ordered `execution.stages` and an empty
`argv`. The runner executes each registered read-only full stage once and records distinct
child receipts, command results, input hashes and logs under the parent execution.
Use `checks results EXECUTION_ID` to retrieve the parent and child results. A stage that never ran has
no receipt and cannot satisfy its gate. A `codegen` command may declare exact owned `outputs`; the runner
records before/after hashes and checks immutability of other declared inputs.

A registered composite test stage supplies one log record
`FACTORY_TEST_SELECTION {"mode":"full","selected":N,"completed":N}` from its
actual test runner or wrapper. N is positive and reflects completed tests. A
missing, filtered or incomplete selection blocks the composite. Generation
with declared outputs uses a separate assigned writer command.

### Discovered test files

When tests are selected by discovery, the project can set `execution.selection_files: true`
on the registered test command. Its runner emits one `FACTORY_TEST_SELECTION` JSON
record with full selected/completed counts and `files`, the distinct workspace-relative
paths of the tests actually executed. For example,
`{"mode":"full","selected":3,"completed":3,"files":["tests/test_history.py"]}`.
The receipt stores this selection. The project runner must report every executed test
file. A reported path without a recorded digest in the pre-command snapshot blocks
the receipt. Declare stable inputs in the project check and include newly written tests in the
locked task scope. The Factory does not infer discovery semantics from process arguments.
