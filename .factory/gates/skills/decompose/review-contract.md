# TaskReviewer evidence

Read the locked plan, checked tasks and selected project documents.
Copy identity from the bound `review_request` and the full `request_hash`
from the packet. Keep all 64 characters. Never substitute `artifact_hash`.
The coordinator records the response through `decompose run report`.

For a verdict return exactly these schema keys, with no extra report field
(including `project_documents_read`). Cite actual project document read paths in
relevant `criteria[].evidence` and, if pertinent, `findings[].evidence`:

```json
{
  "request_hash": "<request_hash from packet>",
  "run_id": "<from request>",
  "assignment_id": "<from request>",
  "reviewer_id": "<from request>",
  "role": "task-reviewer",
  "verdict": "APPROVE",
  "criteria": [
    {"id": "plan-coverage", "status": "PASS", "message": "<actual conclusion>", "evidence": ["<plan/task paths and locations>"]},
    {"id": "task-cohesion", "status": "PASS", "message": "<actual conclusion>", "evidence": ["<task paths and locations>"]},
    {"id": "architecture", "status": "PASS", "message": "<actual conclusion>", "evidence": ["<project policy/task paths>"]},
    {"id": "verification", "status": "PASS", "message": "<actual conclusion>", "evidence": ["<AC and verification paths>"]}
  ],
  "findings": []
}
```

Use NEEDS_WORK for defects and BLOCKED for inaccessible evidence.
A missing product decision takes the separate `SEMANTIC_GAP` command.
Criteria use PASS/FAIL/BLOCKED. Findings contain unique id, boolean
blocking, message and nonempty evidence list. Empty findings is allowed only when
there are none. APPROVE with a blocking finding does not open the gate.

After authorized repair, deliver changed files and the complete
[manifest](../../../skills/factory-decompose/references/generation-contract.md#completion-handoff).
On the new ticket review `files` against `progress.received`.
`author_manifest` preserves the original delivery. With `repaired: true`
expect new hashes for corrected files.
