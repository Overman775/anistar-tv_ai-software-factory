# Capture an observed case

Review the full catalog and all packet incidents together. For each relevant reference use the workflow CLI's `read-report RUN NODE DISPATCH`. Compare earlier failures in `reports` with the correction in `accepted_reports`, including linked retro. Check source evidence, reported `applied_lessons` and each archived `applied_cases` example against the accepted result. Retrieval alone proves no reuse.

For a failure followed by a correction read `feedback EVENT INCIDENT_ID`. Inspect the original wording, hits and order even if a later search succeeded. A true `same_catalog` confirms those revisions existed. Otherwise establish the prior revision from a hit or dated evidence. A miss, lookup error or today's card alone cannot establish a failed lesson.

- If an existing fix was missed, replay the query. For wrong or ambiguous advice reproduce the specific failing action. Return ID, symptom or example and expected action to the coordinator for targeted Edit. Leave Capture pending until queued.
- Leave clear but ignored advice and correctly rejected hits alone. Skip unsupported claims. Keep unresolved evidence blockers open.

Before drafting, run `search "SYMPTOM"` with ordinary project-language wording available before diagnosis, even for English cards. Compare conditions and actions across roles and languages. Keep a stable ID per action. Prefer project scope. Factory lessons must stand alone in English with a portable trigger and verifiable result.

Supply `id`, `scope`, `title`, `applies_when`, `observed` and `action`. Check the fix against the source. Search returns `applies_when` and `action`, so include any essential exception there. Resolve any `implementation` link from the card's directory. Use symptom words and short Russian and English Obsidian `tags` without leading #. Preserve legacy concepts. Keep `roles` separate.

Follow the contract for publication. For a run add `--incident INCIDENT_ID` from `event.incidents` to each write. Omit it for standalone events. Check the current revision for each further incident on the same card. On an explicitly assigned installed `accept` analysis use `propose EVENT DOCUMENT --dispatch DISPATCH --incident INCIDENT_ID` with the same revision rules for project proposals only. Complete analysis without awaiting approval.

After publication replay saved queries. Report whether the intended ID is in the ordinary top three and request targeted Edit for a warranted miss. Resolve once for the whole packet.
