# Dispatch Teacher

Use `factory lessons` in the attached checkout or `.factory/tooling/bin/cli lessons` in source.
Local Host owns automatic post-acceptance analysis, including launch, proposal storage and completion. Inspect its status without dispatching another worker.

For manual intake or confirmed retro use the returned event. For direct workflow archival read `after_archive.event_id` when ready in `cli workflow next`. One Capture covers the whole run including linked retro notes. For verified reuse outside the workflow use `capture-case RUN NODE DISPATCH OBSERVATION` with the verification result.

Resume from `pending`, even after cleanup. Read `route EVENT` for operation and pinned instructions. Do not re-register or run a job under changed handlers. Restore its handlers or obtain a new assignment. Completed automatic proposals remain readable.

For `waiting`, take the open key from the route. Record a clarification with `reply EVENT QUESTION_KEY REFERENCE ANSWER` and reconcile the original assignment. If the owner supersedes it, register the new work first, then close the old request with `complete EVENT --cancelled-by REPLY_REF`. For cancellation just close it.

## Manual assignment

Run `teacher-launch EVENT`. Start only on `spawn` or `prepare_acp`. Honor the returned adapter, model ID, effort, capacity, permissions, MCP allowlist and enforcement. For Codex native use a fresh generic worker with those `model` and `reasoning_effort` values and `fork_turns="none"`. Report missing profile or unavailable launch and leave pending.

Bind the observed handle with `teacher-launch EVENT --bind DISPATCH HANDLE`. On `reconcile` or lost response check the existing worker. Only after verified cessation use `--stopped DISPATCH EVIDENCE` and reclaim with the returned `--ticket`.

Pass checkout, mode, AGENTS.md, event, dispatch, pinned owner text and authorized scope. Supply persona, contract, Teacher gates, Worker Rules, profile permissions, worker adapter and one procedure only — [Capture](capture.md), [Edit](edit.md), or [Refresh](refresh.md) for audit or delete. Verify the durable result and report handle, model and effort.

For a warranted repair queue `user INCIDENT SOURCE OBSERVATION --edit ID` with original incident, stable review reference, failed example or query and expected action. Mark it editorial. Queue before closing the review event, then dispatch Edit. Report any remaining miss and stop for that ID.
