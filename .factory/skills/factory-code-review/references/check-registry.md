# Review Check Registry

Review beyond the required minimum. The [core criteria](../../../tooling/factory/project/review_definition.py)
define three directions for one main Reviewer. `SYS-INTENT` belongs to
`verification-quality`. Direction labels do not create separate assignments. Pinned project gates add criteria
without replacing core IDs. Apply [selected rules](../../../contracts/common/project-policy.md)
within their scope.

- `PASS` and `FINDING` need structured evidence.
- `NOT_APPLICABLE` requires a reason and a conditional gate. Core gates are universal.
- `NOT_RUN` requires a concrete reason and makes the pipeline `INCOMPLETE`.

## Commands

Pin mandatory project commands and additional checks by ID and exact
execution. Explain an empty selection. A composite pins an ordered list
of distinct, active direct commands. Use the declared stages and their
prerequisites. Require a result for each planned check. No substitution
or later waiver by `NOT_APPLICABLE`. Missing results block completion.
A failed entry check stops Review with an incomplete report.

`timeout_seconds` defaults to 600 (range 1–86400). Unavailable commands
record `error` and a null `exit_code`. Check `stdout_truncated` and
`stderr_truncated`. Where supplied, `stdout_excerpt` and `stderr_excerpt`
show up to 24 KiB per stream. `stdout_path` and `stderr_path` locate full logs.
