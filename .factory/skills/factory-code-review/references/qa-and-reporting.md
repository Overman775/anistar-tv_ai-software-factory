# QA and Reporting

QA reads the pinned subject, command receipts and accepted direction reports
from the main ticket. Challenge high-risk PASS/NOT_APPLICABLE assessments with
primary evidence. Record every dismissal and merge. Copy all identity fields
from the run into the QA submission.

## QA Output

```json
{
  "schema_version": "5",
  "review_id": "id",
  "mode": "local | branch | pr | feature",
  "base_sha": "sha or null",
  "head_sha": "sha",
  "scope_hash": "sha256",
  "snapshot_id": "sha256",
  "code_verdict": "APPROVE | NEEDS_WORK | RETHINK",
  "semantic_gap": null,
  "added_findings": [{
    "finding_id": "QA-1",
    "gate_id": "RUN-BEHAVIOR",
    "path": "file.dart",
    "line": 10,
    "rule": "QA-discovered rule",
    "description": "concrete impact",
    "fix": "bounded correction",
    "severity": "high",
    "confidence": "high",
    "evidence": [{"kind": "source", "path": "file.dart", "line": 10, "side": "new"}]
  }],
  "dismissals": [{
    "finding_id": "RUN-3",
    "reason": "concrete counterexample disproves the reported defect and impact",
    "evidence": [{"kind": "source", "path": "file.dart", "line": 10, "side": "new"}]
  }],
  "severity_overrides": [{
    "finding_id": "RUN-1",
    "severity": "high",
    "reason": "evidence-backed correction"
  }],
  "manual_merges": [{
    "source_ids": ["RUN-1", "VER-2"],
    "reason": "same demonstrated defect",
    "finding": {
      "finding_id": "QA-M1",
      "gate_id": "RUN-BEHAVIOR",
      "path": "file.dart",
      "line": 10,
      "rule": "merged rule",
      "description": "shared impact",
      "fix": "single bounded fix",
      "severity": "high",
      "confidence": "high",
      "evidence": [
        {"kind": "source", "path": "file.dart", "line": 10, "side": "new"}
      ]
    }
  }],
  "finding_resolutions": [{
    "finding_id": "PRIOR-1",
    "status": "resolved",
    "reason": "Current code proves the originally reported case now produces one entry.",
    "evidence": [{"kind": "source", "path": "file.dart", "line": 10, "side": "new"}]
  }],
  "notes": []
}
```

- Dismiss false positives only after checking source, original rule, claimed
  impact, and counterexample. Disagreement with severity uses an override.
- `dismissals` is optional. Each decision targets one valid source finding ID
  exactly once, before overrides and merges. Requires nonblank reason and
  nonempty current evidence validated against this review's scope/diff or
  feature bytes. Include source/binary/file-operation evidence; tool evidence
  may supplement it, never substitute a generic passing command.
- Dismissal removes the finding from active verdict blockers only. Validator
  retains complete original finding, source IDs/lenses, original severity,
  reason, and QA evidence in `dismissed_findings`; report internals show them.
  Semantic refutation remains QA's responsibility; validator checks evidence
  identity and location, not whether the counterexample proves the claim false.
- Unknown/repeated target, stale QA identity, malformed reason/evidence, or
  invalid evidence leaves the original active and makes pipeline incomplete.
  Dismissed IDs remain reserved; overrides/merges cannot target them or reuse
  their IDs. Dismissing one source does not dismiss another finding.
- Severity override requires explanation.
- Added finding is QA provenance (`found_by: ["qa"]`) with its own source ID.
  It must use a current routed gate and pass normal finding path, evidence,
  severity, confidence, and fix validation. QA may challenge lens `PASS`.
- Finding IDs are globally unique. A QA addition colliding with a validated
  lens finding or earlier QA addition is excluded; original valid finding
  remains visible and pipeline becomes incomplete.
- Manual merge requires at least two valid source IDs and preserves them.
- Invalid merge leaves source findings intact and makes pipeline incomplete.
- `RETHINK` requires nonempty `semantic_gap`; other verdicts require null.
- On a linked candidate, assess each `previous_findings` ID. In
  `finding_resolutions`, record `resolved` with current evidence or `open` with
  the remaining issue. Prior findings without a supported resolution stay open.
  For a finding tied to mutation sensitivity, submit the required mutation
  result for the same scenario on the current candidate as well.
- Active Critical/High or executed tool failure prohibits `APPROVE`.
  Dismissal never clears tool failures, missing work, or structural errors.

`file_coverage` records the operations associated with each candidate path.
Use exact old-side, new-side, binary or operation evidence to show what Review
read. A path without a citation is shown as skipped with a reason. Command
receipts and unchanged consumer evidence keep their own context.

## Publication and validator boundary

Publish the assessed result with `review run finish --run RUN --input QA_FILE
--request KEY`. Read that exact publication using `review run report --run RUN
--version VERSION`. The reference binds the run ID, publication number,
snapshot and structured result hash. Publish `APPROVE`, `NEEDS_WORK` or
`RETHINK` only as the technical verdict. The tool records `pipeline_status`
separately and can publish an incomplete result without a verdict when an
entry check stops the run.

For the owner, summarize in the dialogue language. Lead with the observed
effect, the failed route and next action, or the confirmed result. Cite the
exact publication number and command to read its details. When citing an
acceptance criterion, preserve its original wording, ID, and outcome. Keep
worker reports in English. Keep related baseline defects in an informational
line with their evidence.

Validator checks:

- schema 5 manifest identity, snapshot and authoritative scope/diff hash;
- exactly three unique direction outputs in the main Review submission;
- exact universal/conditional gate coverage;
- gate statuses, reasons, and structured evidence;
- finding ownership, scoped path, added/deleted/binary/file-operation evidence, fix,
  confidence, severity;
- exact selected command coverage, pinned executions and raw command records;
- QA evidence-backed dismissals, preserved originals, overrides/merges and verdict constraints;
- QA-added findings, global finding-ID collisions, and failing-command evidence;
- escaped current Markdown.

Validator does not infer intent/severity, derive exact commands, treat
Policy/Graph as gates, or defend against a writer controlling shared workspace.

Selected command cannot be waived with NOT_APPLICABLE.
`NOT_RUN` remains incomplete. Command records carry bounded stdout/stderr
excerpts and truncation flags. The finalized Review result carries check
receipts, including execution identities, per-stage outcomes and log hashes.

## Partial Truth

Structural error makes pipeline `INCOMPLETE`. Finding remains reportable when
its identity, ownership, path, evidence, and fields validate independently.
Malformed finding is excluded. Missing gate/lens/tool cannot erase valid
findings from other artifacts.

Renderer consumes validator-owned result only. All untrusted strings are
Markdown/HTML escaped and flattened to one line.
