---
name: factory-lessons
description: "Manage project or factory lessons on owner request: remember an observed case, edit a card, delete it, review a search miss or misapplied lesson, merge duplicates or audit the catalog."
---

# Manage lessons

Use `factory lessons` in the attached checkout or `.factory/tooling/bin/cli lessons` in source.
Select one operation per `user INCIDENT SOURCE OBSERVATION` request. Include the message reference and relevant excerpt. Use the known incident or the reference itself. Retry with identical inputs.

- `--capture` saves a case. Use `--new-observation` for fresh evidence of the same incident. Keep standing preferences in the client.
- `--edit ID` targets one card. Clarify ambiguity first. Include any failed query or application example.
- `--audit` covers review, merge, replacement or retirement.
- `--delete ID` pins a revision for explicit owner deletion only.

For approval, inspect the complete shareable proposal in `route EVENT`. Register its incident with the owner's approval reference, `--proposal EVENT DOCUMENT` and either `--capture` (new) or `--edit ID` (existing). A stale base requires fresh authorization.

[Dispatch or resume the event](references/dispatch.md).
