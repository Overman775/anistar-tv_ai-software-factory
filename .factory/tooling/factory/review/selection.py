"""Account for both sides of each Review operation before producing material."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict
from typing import Any, Literal, cast

from factory.review.path_policy import PathDecision, PathPolicy, Role
from factory.review.protocol.shapes import SelectedOperation, SideSelection
from factory.runtime.workflow_core import graph_identity

OperationKind = Literal["add", "delete", "modify", "rename", "feature"]


def operation(
    policy: PathPolicy, kind: OperationKind, old: str | None, new: str | None
) -> SelectedOperation:
    before = policy.classify(old) if old else None
    after = policy.classify(new) if new else None
    effective = after or before
    assert effective is not None
    secret = next((item for item in (before, after) if item and item.secret), None)
    role = (secret or effective).role
    if role != "excluded" and kind == "rename" and before and before.role == "main":
        role = "main"

    def material(value: PathDecision | None) -> SideSelection | None:
        if value is None:
            return None
        return {
            "role": value.role,
            "reason": value.reason,
            "matches": [cast(Any, asdict(match)) for match in value.matches],
            "secret": value.secret,
        }

    return {
        "id": graph_identity([kind, old, new]),
        "kind": kind,
        "role": role,
        "old": old,
        "new": new,
        "old_access": material(before),
        "new_access": material(after),
        "reason": (secret or effective).reason,
        "additions": 0,
        "deletions": 0,
    }


AMBIGUOUS_MOVE = "Cannot separate an unpaired deletion and addition across secret scope"


def uncertain_operations(
    rows: list[SelectedOperation],
    *,
    outside_additions: frozenset[bool] = frozenset(),
    outside_deletions: frozenset[bool] = frozenset(),
) -> set[str]:
    added = [row for row in rows if row["kind"] == "add"]
    deleted = [row for row in rows if row["kind"] == "delete"]
    new_secrecy = {row["new_access"]["secret"] for row in added if row["new_access"] is not None}
    old_secrecy = {row["old_access"]["secret"] for row in deleted if row["old_access"] is not None}
    new_secrecy.update(outside_additions)
    old_secrecy.update(outside_deletions)
    return {
        row["id"]
        for row in added
        if (candidate := row["new_access"]) is not None and (not candidate["secret"]) in old_secrecy
    } | {
        row["id"]
        for row in deleted
        if (old := row["old_access"]) is not None and (not old["secret"]) in new_secrecy
    }


def hold_uncertain(rows: list[SelectedOperation], uncertain: set[str]) -> str | None:
    matched = False
    for row in rows:
        if row["id"] in uncertain:
            row["role"] = "excluded"
            row["reason"] = AMBIGUOUS_MOVE
            matched = True
    return AMBIGUOUS_MOVE if matched else None


def paths(rows: list[SelectedOperation], *, role: Role | None = None) -> list[str]:
    return sorted(
        {
            path
            for row in rows
            if role is None or row["role"] == role
            for path in (row["old"], row["new"])
            if path is not None
        }
    )


def visible_paths(rows: list[SelectedOperation]) -> list[str]:
    return paths([row for row in rows if row["role"] != "excluded"])


def counts(rows: list[SelectedOperation]) -> dict[str, int]:
    main = [row for row in rows if row["role"] == "main"]
    test = [row for row in rows if row["role"] == "test"]
    assigned = main or test
    return {
        "assigned_files": len(assigned),
        "assigned_lines": sum(row["additions"] + row["deletions"] for row in assigned),
        "test_context_files": len(test) if main else 0,
        "excluded_files": sum(row["role"] == "excluded" for row in rows),
    }


def record_counts(rows: list[SelectedOperation], diff: dict[str, Any]) -> None:
    added = Counter(path for path, _ in diff.get("new", []))
    deleted = Counter(path for path, _ in diff.get("old", []))
    for row in rows:
        if row["role"] != "excluded":
            current = row["new"] or row["old"]
            before = row["old"]
            row["additions"] = added[current]
            row["deletions"] = deleted[before] + (
                deleted[current]
                if current != before
                and any(
                    op.get("operation") == "rename"
                    for op in diff.get("file_operations", {}).get(current, [])
                )
                else 0
            )
