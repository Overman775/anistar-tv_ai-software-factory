# AniStar TV

Flutter Android TV/mobile. CleanArch. Riverpod DI, BLoC, native HLS. FVM, Dart pub workspace, Melos.

## Agents

factory-install → factory setup, diagnosis and update
anistar-install → AniStar application toolchain and environment
anistar-flutter-update → SDK/dependencies
impeccable → UI/UX
graphify → architecture/flow

factory-planning → factory-decompose → factory-implement
factory-code-review / factory-code-audit / factory-code-debt / factory-pr → focused workflows

For factory execution, use [.factory/skills/factory-implement/SKILL.md](.factory/skills/factory-implement/SKILL.md).
Read [.factory/factory.yaml](.factory/factory.yaml), its configured router and
[.factory/workflow/orchestration.md](.factory/workflow/orchestration.md).
Factory CLI: `.factory/tooling/bin/cli help agents` (macOS/Linux); Windows: `.\.factory\tooling\bin\cli.cmd help agents`.
factory-meta-retro → session retrospective
factory-meta-self-improvement → factory improvements

## BLOCK

- No `dynamic` → `Object?` + type checks.
- No `print` → `Logger`; no credentials, cookies, raw HTML or signed URLs in logs.
- No unjustified ignores or imports from another package’s private `src/`; presentation uses domain contracts.
- Repositories → `BaseRepository`, `Result`/`Failure`.
- No manual generated-file edits.

## Exec

- Clarify missing behavior/scope; resolve routine choices from project patterns.
- Minimal changes; preserve user work; no adjacent refactors.
- Read actual applicable docs; pass their concrete paths to delegated roles; verify before claiming success.
- For feature behavior, domain terms, ownership or cross-feature changes, read `docs/01_01_domain_glossary.md` and `docs/01_02_feature_responsibilities.md`, then the affected specifications. Pass these concrete paths to delegated roles working on that scope. Keep the existing feature-based CleanArch.
- TV layout/focus/controls/motion → ADR-0008 and linked specs; update regression tests together.
- Commits, push, releases and publication require an explicit request.

## Workflow (fvm)

- Commands and gates: `docs/melos_tooling.md`; versions: `docs/vcs_guidelines.md`.
- Bootstrap: `fvm dart run melos bootstrap --enforce-lockfile`.
- Generate: `fvm dart run melos run generate`; Flutter/Gradle/codegen sequentially.
- Checks: `check` → fixture `test:e2e` → `build:android:prod:apk` through `fvm dart run melos run`.
- Tests in root `test/`; single: `fvm flutter test <file> --reporter=failures-only`.
- Update goldens affected by the current task within its authorized scope. Review PNG diffs and rerun comparison. Live tests require explicit scope. Report fresh results and blockers.

## Docs

- **UI prototype (visual reference):** `prototype/index.html`, `prototype/app.js`, `prototype/app.css`, `prototype/responsive.css`; handoff: `prototype/DESIGN-HANDOFF.md`. Flutter production code belongs in `lib/`.
- **Product:** `PRODUCT.md`
- **Arch/DI:** `docs/01_architecture_principles.md`
- **Domain terms:** `docs/01_01_domain_glossary.md`
- **Feature ownership/interactions:** `docs/01_02_feature_responsibilities.md`
- **Decisions:** `docs/adr/README.md`
- **Specifications:** `docs/specs/README.md`
- **Doc templates:** `docs/templates/README.md` — guides, ADR, specifications, intent, README; read the matching template before creating a document.
- **Structure:** `docs/02_project_structure.md`
- **Rules:** `docs/03_codestyle_and_rules.md`
- **Network/playback:** `docs/04_network_and_playback.md`
- **Testing:** `docs/05_development_and_testing.md`
- **UI Kit:** `lib/packages/ui_kit/README.md`
- **Core:** `infrastructure/core/README.md`
- **Other docs/packages:** `docs/README.md`

## Style

Concise, direct. Preserve exact commands, paths and technical terms.

## graphify

- `/graphify` → read the installed skill first.
- If `graphify-out/graph.json` exists, start codebase questions with `graphify query`; use `path`/`explain` for relationships/concepts. Dirty graph files do not justify skipping it.
- Graph absent → targeted source search. Wiki index → broad navigation; full report only when needed.
- The task owner performs one final `graphify update .` after all writers finish,
  when indexed inputs changed and Graphify is available. Delegates may query the
  current graph for navigation; the owner refreshes it again only if a later
  change modifies indexed inputs.
