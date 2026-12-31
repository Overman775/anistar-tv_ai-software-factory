# Coding Principles

Before editing trace the affected code, every caller, tests, fixtures,
configuration and exports. Check state transitions, data loss and exposure.
Fix shared causes at their source when behavior and ownership permit.
Hand off paths outside your scope.

Choose the first complete solution. Drop speculative work. Prefer the
project’s component or pattern, then the platform, then installed
dependencies. Avoid new dependencies for a few lines. Write the minimum
readable code, one line when clear.

Preserve required interfaces, layers, validation and error handling.
Keep native values unless conversion is required. Protect security,
data, accessibility, hardware calibration and tests. Explain non-obvious
choices. Respect existing comments.

Mark an agreed shortcut `factory-debt: <the limit>, <when to upgrade>`.
Required work cannot be deferred this way.
