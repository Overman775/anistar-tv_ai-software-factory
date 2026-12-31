---
name: factory-code-debt
description: "Collect explicit technical-debt comments into a read-only ledger of limits and revisit triggers. Use for list deferred work, debt ledger, factory-debt, collect technical debt, deferred compromises. Includes legacy shortcut/ponytail markers. Unmarked code problems belong to factory-code-audit; PR review belongs to factory-code-review."
---

# Factory Code Debt

Follow [communication](../../contracts/common/communication.md),
[project policy](../../contracts/common/project-policy.md) and AGENTS.md.
Use the policy's checkout launcher and scopes for
`project context --process code-debt --audience coordinator`. Read the selected material.

## Scan

Use the named path or current project repo. Clarify an unknown root.
Search literal markers including hidden and untracked source. Skip .git,
ignored dependencies, build output and caches.

```sh
rg --hidden --line-number --no-heading --glob '!.git' -F -e 'factory-debt:' -e 'shortcut:' -e 'ponytail:' .
```

For a requested custom marker pass the exact token as one literal argument
with `-e`. Never add punctuation or interpolate shell code. Exit 1 without
diagnostics means no matches. Read clipped output in full. Errors and
unreadable files leave the scan incomplete.

Inspect adjacent lines, including multiline comments. Keep actual deferrals.
Exclude strings, examples, copied instructions and keyboard shortcuts.
Use only stated decisions, ceilings and revisit triggers. Leave missing
facts unknown. Use Git attribution only on request. Authorship proves no
ownership or approval.

## Output

Give scope, markers and completeness. Group by file, one row per genuine
marker without a cap. Keep wording exact where summarizing could invent facts.

`<file>:<line> | marker | decision | ceiling | revisit trigger | flags`

Flag missing limits with `no-limit` and missing concrete revisit conditions
or upgrade paths with `no-trigger`. “Later” alone is insufficient. Total
markers, missing limits and missing triggers. List omissions and errors.
Only a complete empty scan supports “No marked debt in scanned scope.”

## Boundaries

Return this one-time inventory in chat. Save only on request, using an
unoccupied path if unspecified. No edits, tickets, closure or monitoring.
Route unmarked issues and exceeded limits to
[Code Audit](../factory-code-audit/SKILL.md).

For authorized fixes pass exact rows, current source and known limits to
[Implement](../factory-implement/SKILL.md). Resolve unspecified behavior
through source intake before implementation. No extra approval gate.
