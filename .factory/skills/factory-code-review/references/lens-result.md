# Review direction result

Submit `reports` with one object per direction. Copy the first seven fields
from the bound packet into each object. Keep `snapshot_id` at this level.
Use the packet's gate IDs and the [completion gates](../../../gates/roles/reviewer.md).

```json
{
  "schema_version": "5",
  "review_id": "id",
  "mode": "local | branch | pr | feature",
  "base_sha": "sha or null",
  "head_sha": "sha",
  "scope_hash": "sha256",
  "snapshot_id": "sha256",
  "lens": "system-design | runtime-safety | verification-quality",
  "done_signal": "COMPLETE",
  "gates": [{
    "gate_id": "owned gate",
    "status": "PASS | FINDING | NOT_APPLICABLE | NOT_RUN",
    "evidence": [{"kind":"source","path":"file","line":10,"side":"new","quote":"exact text"}],
    "reason": "required for NOT_APPLICABLE or NOT_RUN"
  }],
  "findings": [{
    "finding_id": "unique stable ID",
    "gate_id": "owned gate or null",
    "path": "file",
    "line": 10,
    "rule": "violated rule",
    "description": "reachable trigger, cause and impact",
    "fix": "bounded correction",
    "severity": "critical | high | medium",
    "confidence": "high | medium | low",
    "evidence": [{"kind":"source","path":"file","line":10,"side":"new","quote":"exact text"}]
  }]
}
```

## Locations and evidence

- For a changed line omit `kind` on the finding. Match its path and line
  to `source` evidence. Use the added line on `new`, deleted line on `old`,
  or current line on `new` in feature mode. Give a short exact quote from
  that line. Distinct findings may share a location. Omit `rule_id`.
- For a project norm cite the delivered instruction in `rule_reference`
  with its `path`, `side`, `layer`, `source`, `text_sha256`, `line` and
  exact `quote`. Establish the rule's applicability to this operation first.
- For binary or file operations use `line: null`. Match mode or rename
  metadata to the paired extended diff headers. Use the destination path
  and explain the effect on consumers. Feature mode has no file operations.
  Never recast text as binary. Tool evidence supplements a location.

```json
{"kind":"tool","tool_id":"static","command_index":0}
{"kind":"binary","path":"asset.png"}
{"kind":"file_operation","path":"scripts/start.sh","operation":"mode","old_mode":"100755","new_mode":"100644"}
{"kind":"file_operation","path":"scripts/start.sh","operation":"rename","old_path":"scripts/old.sh","new_path":"scripts/start.sh"}
```

## Missing requirements and supporting context

For genuinely absent behavior use `kind: missing-requirement` with null
`path` and `line`. Describe inspected code and the gap in `investigation`.
Cite both a captured requirement and evidence of the investigation.

```json
[{"kind":"requirement","requirement_id":"AC1"},
 {"kind":"inspection","path":"lib/service.dart","line":12}]
```

Use `inspection` for unchanged consumers too. Without a quote it must resolve
within pinned `source_evidence`. For other authorized pinned files give the
side and exact quote at the cited line. The default side is `new`.
