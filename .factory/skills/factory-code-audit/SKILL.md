---
name: factory-code-audit
description: "Read-only quality audit of an existing project, package or subsystem: bugs, safety, load, tests, speed and unnecessary complexity. Use for audit this codebase, find bloat, what can we simplify, audit the project, find issues, simplify the module. PR/branch change review uses factory-code-review; marked debt inventory uses factory-code-debt."
---

# Factory Code Audit

Read [communication](../../contracts/common/communication.md),
[project policy](../../contracts/common/project-policy.md) and
[review principles](../../contracts/common/review-principles.md).
Use the policy's checkout launcher and scopes for
`project context --process code-audit --audience coordinator`. Read the selected material.

## Boundaries and routing

One coordinator audits current source, including existing problems. Use the
requested focus or cover all six areas. Simplification requests focus on
Lean. Route PR, branch and diff review with the original focus to
[Code Review](../factory-code-review/SKILL.md) and marked inventory to
[Code Debt](../factory-code-debt/SKILL.md).

Read and report only. Run only permitted non-mutating checks after reading
project instructions. No edits, generation, formatting, installs or automatic
fixes. Return in chat. Save only on request or for an authorized handoff at
an unoccupied path. No release approval.

## 1. Map first

- Resolve the named scope or default to the project repo. Clarify an
  unknown root or conflicting targets. Read AGENTS.md, README, dependencies,
  build and deployment config, entry points, tests and project contracts.
- Record HEAD if available, dirty and untracked scope and hashes of cited
  files. Preserve local work. Revalidate cited bytes before reporting or
  handoff. Recheck changes or mark evidence stale.
- Trace inputs through state and storage to outputs. Read high-impact paths
  fully, including access checks, writes, background work and shared state. Establish
  expected load and assumptions. On large projects disclose sampling.
- Skip dependencies and build output. Trace generated contracts to maintained
  sources. Keep docs, config and factory instruction changes in explicit scope.

## 2. Look for

Apply shared criteria to the requested scope.

- **Bug** — wrong results, edge cases and inconsistent callers.
- **Risk** — trust boundaries, lost data and swallowed failures.
- **Scale** — races, repeated work or growth beyond expected load.
- **Missing test** — risky behavior without a test that detects failure.
  Keep [required suites](../../gates/common/verification-rules.md).
- **Speed** — costly paths. Separate reasoning from measurements.
- **Lean** — deletion, reuse or simpler boundaries preserving behavior.

## 3. Check before you report

Confirm condition, cause and consequence. For Lean show redundancy,
replacement and preservation evidence. Check callers, dynamic references,
tests, fixtures and config before claiming code is unused. Compare documented
shortcuts with current requirements and load. Markers alone grant no approval.
Keep the smallest correct fix consistent with project layers, validation,
safety, accessibility, tests, logging, lifecycle and resource rules.

## 4. Output

Start with purpose, scope, focus, source version and load. Rank up to 20
confirmed findings under Must fix, Should fix and Nice to have. Number across
groups. State count and importance of omitted findings. Cite each affected site by
current `path:line`, including every occurrence in a combined finding.
Give evidence without secrets, purpose, problem, bounded fix, consequence
of delay and verification needed.

End with Verdict on inspected scope, Lean estimate with basis or unknown,
Checked flows and actual commands with cwd and exit code, and Not checked
areas and limitations. Say when none found. Material gaps or stale evidence
leave the audit incomplete.

## Apply selected findings

Pass authorized fixes to [Implement](../factory-implement/SKILL.md) with
stable finding IDs, scope, current revision and hashes, evidence, behavior,
invariants and checks. Revalidate before edits. Use task guidance for bugs,
refactor guidance for behavior-preserving changes and source intake for
material decisions. Honor existing scope. Commit, push and publication
require explicit authority.
