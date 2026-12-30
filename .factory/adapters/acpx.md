# ACP / acpx adapter

Read [shared coordinator adapter rules](common.md) before dispatch.

This adapter implements configured `runner: acpx` through
`factory acpx`; it shares the same orchestration/role contracts
as native agents. ACP is the protocol, acpx is the client, and `opencode acp`
is the configured OpenCode entry point. None is a replacement for workflow policy.

Syntax is based on acpx v0.21.0 at
`c0b9dfdfad12ed4fc000b8ef2efc4b5644f1c3dc` ([CLI](https://github.com/openclaw/acpx/blob/c0b9dfdfad12ed4fc000b8ef2efc4b5644f1c3dc/docs/CLI.md)).
Install the pinned ACPX client with `factory integrations install acpx`. It uses
`~/.factory/integrations/acpx/installed/node_modules/.bin/acpx` (`acpx.cmd` on
Windows). Backend installation, setup and authentication are separate project
operations. Check backend capabilities before dispatch. The configured slot
limit represents factory capacity.

## Setup and preflight

```bash
factory acpx doctor
factory acpx setup opencode
```

Setup validates executable and merges only `agents.opencode.argv` into the consumer
`.acpxrc.json`. It refuses a conflicting alias and preserves other configuration.
This is a project file change; include it in installation scope, not a task's
secret-bearing history. Credentials stay in provider-managed storage, not YAML.
Doctor only reports executable discovery; it does not prove an authenticated
session or working model. Paths with spaces are individual argv values.

Check model selection, filesystem/terminal access, tool permission behavior,
workspace and session resume support before product work. `models.*.id: null`
accepts the configured default only when no exact user model is required. An
explicit ID is passed with acpx's capability-dependent `--model`; unsupported
selection blocks instead of guessing. Inspect returned `configOptions`/model
metadata and bridge/provider identity. Record actual model using workflow bind;
if identity cannot be established, do not send the task. Recheck after reconnect
or model switch.

For OpenCode, the helper applies an explicit model effort to the named session
with `acpx <connection> set effort VALUE -s SESSION` before sending each
assignment. A failed set blocks prompt delivery and records an unknown attempt
for reconciliation. Other harnesses require their own confirmed mapping.

## Dispatch

The following `cli` workflow and ACPX dispatch examples describe the source-development layout (`.factory/tooling/bin/cli`); installed Local dispatch routes are not qualified here.

The current helper dispatches Implement graph nodes. Other processes keep their
own dispatch/staging; a context packet alone does not provide an ACP session driver.

1. Parent `claim`s a ready node. Native and connection pools use the limits in
   the active YAML. Each pool is shared across roles. Do not use one ACP session for
   parallel agents; ZCode can preempt a concurrent turn in the same session.
2. `cli acpx prepare NODE` uses the shared context builder to write role/contract,
   worker adapter, applicable stage rules, source assignment and actual required
   project documents to a unique prompt file. Coordinator policies stay with the parent.
   It returns the session name and command argv. Passing a filename without
   reading its content would not load instructions; the helper sends the content.
3. For a new logical agent epoch run `cli acpx run NODE create --dispatch DISPATCH_ID`, then
   `cli acpx run NODE show --dispatch DISPATCH_ID`. Creation is journalled first and cannot be blindly
   repeated. Inspect session/model/permission evidence. For continuation reuse
   the existing epoch/session; do not run create again.
4. `cli workflow bind NODE SESSION_NAME ACTUAL_MODEL --dispatch DISPATCH_ID` persists verified identity.
   For native this handle is a host ID; for this adapter it is the prepared
   unique `(connection, absolute cwd, session name)` identity.
5. `cli acpx run NODE prompt --dispatch DISPATCH_ID` launches the argv with `subprocess`, no shell.
   It journals dispatch before sending, stores stdout/stderr and never marks
   the node complete. Parent waits responsively, examines the actual response,
   validates role evidence and calls workflow finish.

The bridge's filesystem access is not limited by an instruction-owned-path list.
The adapter uses the [Implement workspace](../workflow/README.md#workspace-selection)
prepared by the coordinator. Permission mode remains a separate connection setting.
`approve-reads` + noninteractive `fail` blocks writes requiring interactive
approval. `approve-all` requires an explicit `execution.workspace` choice.
Select `worktree` for a separate checkout or explicitly select `shared` to allow
writes in the current checkout. Verify actual backend permissions before starting
work. Neither mode limits what the bridge process can access outside its working
directory. Do not silently add `approve-all` on failure.

## Status, cancellation and uncertain outcomes

Distinguish the logical assignment, ACP session, prompt turn and local command
process/session. Completion of one does not establish the others' completion.
Use the exposed command wait mechanism; inspect backend status when reconciliation
requires it. Do not resend a prompt merely to request a progress update.

In source development, use `.factory/tooling/bin/cli acpx run NODE status --dispatch DISPATCH_ID` or `.factory/tooling/bin/cli acpx run NODE show --dispatch DISPATCH_ID` to inspect.
The `cancel` action requests cancellation, and `close` soft-closes the saved session. Parent uses cancel/close only when authorized by
checkpoint contract. These commands never release workflow ownership by
themselves. Local PID/session status is not definitive proof of backend
termination. Confirm terminal protocol result plus workspace/artifact state.

A nonzero create/prompt exit or interruption becomes `unknown`; slots and writes
stay reserved. Do not auto-send a second prompt or create a replacement agent.
Reconcile state/diff/backend; then accept actual evidence or use the bounded
recovery path. Request IDs are not an exactly-once guarantee. Silence is not
failure; one session has one active turn. Distinguish provider capacity feedback
from authentication/balance/model/tool failures; do not retry every HTTP 429.

Provider quotas may be below the configured limit. Nested ZCode workflow calls and aliases to
one account do not multiply available capacity. Multiple independent checkouts
need a common external admission owner if they share the same account; the
local ledger is not a distributed semaphore. Do not enable acpx flows as a
parallel/durable scheduler without separate verified support.

The adapter returns live stdout/stderr paths plus `run_id`, `dispatch_id`, `stdout_ref` and
`stderr_ref`. In source development, use the refs with `.factory/tooling/bin/cli workflow export-artifact RUN REF NEW_FILE` after
cleanup. The journal stores the original output, including partial output from an interrupted
call. Raw output and frozen assignments can contain sensitive source. The separate usage
snapshot includes only session IDs, attempt metadata and provider counters. While a transport
call or a child still holds an output stream open, archive reports a lock error. Retry after the last writer closes both streams, including when the adapter has exited.

ACP sends the frozen Markdown rendering of the typed assignment with `acpx prompt --file` after binding.
The helper validates the recorded hash and dispatch identity before submission.

## MCP configuration and backend differences

Profile `mcp` entries identify required permitted tools; they are not server
connection definitions and do not contain tool arguments. Resolve each server
alias against the harness tool catalog. Discover parameters via MCP tools/list
inputSchema and pass actual arguments through tools/call. A missing required
tool blocks dispatch; mentioning its name in a prompt does not install it.

The helper does not forward env or mcpServers from factory.yaml. Unsupported
connection fields are rejected. Configure stdio command/args/env or remote
url/headers and credentials in the actual harness, outside factory run state.
The acpx CLI supports --mcp-config, but this helper does not expose that option.
Do not add it as an ignored YAML field or assume ACP injection works in every bridge.

For the ZCode CLI, mcp.servers in ~/.zcode/cli/config.json configures servers;
plugin servers can also be discovered. The current ZCode bridge advertises model
configOptions values as providerId\modelId. Copy the exact advertised value,
including case, rather than substituting a generic model name. ZCode is the
harness; GLM is the model.

svkozak/pi-acp takes model IDs as provider/model. Its MCP parameters are accepted
and stored but not wired into Pi; configure a Pi MCP extension separately.
Pi executes file and terminal operations locally instead of delegating through
ACP fs/terminal. Consequently acpx permission replies and factory read/edit/
commands/web booleans do not establish a sandbox. after_failed_attempts is a
factory coordinator policy, not an ACP or backend retry parameter.

Primary references: [ZCode MCP](https://www.zcode.network/en/docs/mcp-services/),
[ZCode bridge model options](https://github.com/william0wang/zcode-acp/blob/main/src/config/options.ts),
[Pi ACP limitations](https://github.com/svkozak/pi-acp#limitations),
[ACP session setup](https://agentclientprotocol.com/protocol/v1/session-setup),
[MCP tool schema](https://modelcontextprotocol.io/specification/2025-11-25/server/tools).
