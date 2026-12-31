# Decompose delivery

## Transactional staging

Temporary authoring directories are allowed. Delivery stores relative paths and exact bytes by assignment in SQLite. On resume, use the returned hashes to identify missing files. Publish only public task Markdown and generated companions.

## Internal Envelope

Deliver one envelope per scope at `{scope}/task_result.json`.

```json
{
  "source_plan": {
    "plan_id": "payment-trust",
    "revision": 2,
    "hash": "sha256:..."
  },
  "capability_coverage": [
    {
      "capability_id": "CAP-01",
      "task_ids": ["web-view-payment-trust-01"],
      "coverage": "complete"
    }
  ],
  "summary": "...",
  "total_min_hours": 6,
  "total_max_hours": 8,
  "tasks": [
    {
      "id": "web-view-payment-trust-01",
      "acceptance_ids": ["AC-01"],
      "filename": "01-web-view-payment-trust.md",
      "title": "Verifiable outcome",
      "purpose": "functionality",
      "scope": "payment_trust",
      "outcome": "Observable outcome",
      "affected_layers": ["domain", "data", "presentation", "tests"],
      "contract_type": "backend_api",
      "implemented": ["Current slice behavior"],
      "deferred": [],
      "parent_task": null,
      "depends_on": [],
      "blocked_by": [],
      "estimate": {"min_hours": 6, "max_hours": 8, "confidence": "medium"}
    }
  ]
}
```

Use a nonempty `tasks` array even for one task. Regenerate bare tasks, lists
and versioned payloads. Internal schema never appears in final task Markdown.

When `acceptance_ids` is empty, including for technical preparation, supply
nonempty arrays of plan IDs in `contributes_to_acceptance_ids` and local
criteria in `local_acceptance_criteria`. Each criterion needs `id` (e.g. `AC-01`),
`applies_to`, `requirement` and `verification`.

## Envelope checks

- Match the locked source tuple exactly.
- Give every declared capability one disposition. Reference existing tasks.
  If the plan declares capabilities, include each task in a `complete` capability.
- Match Markdown identity, provenance, capabilities, purpose, module and estimate.
- Supply unique, safe `NN-slug.md` basenames using the task ID's final `-NN`,
  as above. Never infer filenames.
