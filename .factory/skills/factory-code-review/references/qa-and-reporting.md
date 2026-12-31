# QA and reporting

Read pinned subject, checks and accepted direction reports. Challenge
high-risk PASS and NOT_APPLICABLE with primary evidence. Copy identity
from the run. Follow `submission_schema` when supplied.

## QA output

```json
{
  "schema_version": "5",
  "review_id": "id",
  "mode": "branch",
  "base_sha": "sha",
  "head_sha": "sha",
  "scope_hash": "sha256",
  "snapshot_id": "sha256",
  "code_verdict": "NEEDS_WORK",
  "semantic_gap": null,
  "dismissals": [{
    "finding_id": "RUN-3",
    "reason": "The preceding guard rejects the empty input before use.",
    "evidence": [{"kind":"source","path":"file.dart","line":10,"side":"new","quote":"if (rows.isEmpty) return;"}]
  }]
}
```

Use current [findings and evidence](lens-result.md#locations-and-evidence).
Include only applicable arrays and optional `notes`.

- In `dismissals` refute the rule violation and its impact with a concrete
  counterexample. Give source, binary or operation evidence. A passing tool
  alone cannot disprove a finding. Dismiss each valid ID at most once,
  before overrides and merges. Keep the original in `dismissed_findings`
  with provenance, severity, reason and evidence. Its ID remains reserved.
- For severity alone use `severity_overrides` with `finding_id`, `severity`
  and `reason`. In `manual_merges` combine only the same demonstrated defect
  with two or more valid `source_ids`, `reason` and complete `finding`.
- `added_findings` require fresh globally unique IDs, current routed gate,
  location, rule, impact, bounded fix, severity, confidence and evidence.
  QA may challenge PASS. Preserve every source ID and author.
- Address all `previous_findings` in `finding_resolutions`. Give `finding_id`,
  `status` (`resolved` or `open`), `reason` and current `evidence`. Prior findings
  stay open without proof. For mutation sensitivity supply the current
  result on the same scenario. Each entry in `effects` needs a `description`,
  an accepted `requirement_id` and primary `evidence`. Match each quote to its
  pinned line.

Active Critical or High and tool failure prohibit `APPROVE`. Use `NEEDS_WORK`
for required correction. Only `RETHINK` requires a nonempty `semantic_gap`.
Otherwise use null. Dismissal cannot clear tool failures or missing work.

## Publication and validator boundary

Use the [exact publication](run-contract.md#publication). Separate
`pipeline_status` from `code_verdict`. Entry stops have no verdict.
Check `file_coverage` for skipped operations, receipt identity, actual
stage outcomes and log hashes. Inspect truncated output where relevant.
The validator checks identity, structure, ownership, locations and receipts.
QA verifies intent, coverage, counterexamples, severity and impact.

Lead with observed outcome and next action. Cite version and read command.
Preserve each cited AC's ID, wording and outcome. Label related baseline
defects with evidence.

## Partial truth

`NOT_RUN`, missing required checks and structural errors make Review
`INCOMPLETE`. Retain independently valid findings even on partial reports.
Exclude invalid findings. Invalid evidence, ID collisions, bad merges or
dismissals leave valid originals active. Render only validated results.
