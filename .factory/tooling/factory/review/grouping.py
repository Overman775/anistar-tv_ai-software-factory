# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 alibaba/open-code-review Contributors
# Adapted from open-code-review d4f568f internal/agent/grouping.go.
# Uses pinned Review operations, strict ranges and saved assignments in place of model dispatch.
"""Pin the Review scope, normalize assignments and gate their completion."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from copy import deepcopy
from typing import Any, cast

from factory.processes.records import ProcessRun
from factory.review import grouping_owner
from factory.review.grouping_records import (
    CHECKPOINT,
    OPERATIONS,
    PROPOSAL,
    RESULT,
    SETTINGS,
    Checkpoint,
    Group,
    GroupCatalog,
    GroupResult,
    Lines,
    NeededLines,
    Operation,
    Proposal,
    ProposedGroup,
    ReadReceipt,
    SavedGrouping,
    Seam,
    SearchReceipt,
    Side,
    validate,
)
from factory.review.protocol.contracts import valid_scope_path
from factory.review.protocol.diff import parse_diff
from factory.runtime.contracts import ReviewGrouping
from factory.runtime.workflow_core import graph_identity, require

FACT = "review_grouping"


def get(run: ProcessRun) -> SavedGrouping | None:
    return cast(SavedGrouping | None, run.state.facts.get(FACT))


def state(run: ProcessRun) -> SavedGrouping:
    value = get(run)
    require(value is not None, "Review has no pinned grouping scope")
    assert value is not None
    return value


def active_sides(operation: Operation) -> set[tuple[str, Side]]:
    sides: set[tuple[str, Side]] = set()
    if operation["old"] is not None:
        sides.add((operation["old"], "old"))
    if operation["new"] is not None:
        sides.add((operation["new"], "new"))
    return sides


def _churn(operation: Operation) -> int:
    return operation["additions"] + operation["deletions"]


def line_ranges(side: Side, numbers: Sequence[int]) -> list[Lines]:
    result: list[Lines] = []
    for number in numbers:
        if result and result[-1]["end"] == number - 1:
            result[-1]["end"] = number
        else:
            result.append({"side": side, "start": number, "end": number})
    return result


def _actual_ranges(operations: list[Operation], diff: str) -> dict[str, list[Lines]]:
    parsed = parse_diff(diff)
    by_side: dict[str, dict[str, list[int]]] = {"old": {}, "new": {}}
    for side, paths in by_side.items():
        for path, line in sorted(parsed[side]):
            paths.setdefault(path, []).append(line)
    result: dict[str, list[Lines]] = {}
    for index, operation in enumerate(operations, 1):
        key_path = operation["new"] or operation["old"]
        assert key_path is not None
        rows: list[Lines] = []
        counts: tuple[tuple[Side, int], ...] = (
            ("old", operation["deletions"]),
            ("new", operation["additions"]),
        )
        for side, count in counts:
            if not count:
                continue
            if operation["kind"] == "feature":
                rows.append({"side": "new", "start": 1, "end": count})
                continue
            source_path = key_path
            if (
                side == "old"
                and operation["kind"] == "rename"
                and operation["old"] in by_side["old"]
            ):
                source_path = operation["old"]
                assert source_path is not None
            numbers = by_side[side].get(source_path, [])
            require(len(numbers) == count, f"Review operation {index} differs from its pinned diff")
            rows.extend(line_ranges(side, numbers))
        result[str(index)] = rows
    return result


def _allowed_operations(operations: object) -> tuple[list[Operation], int]:
    allowed = [
        op
        for op in validate(OPERATIONS, operations, "Invalid Review operations")
        if op["role"] != "excluded"
    ]
    require(len({op["id"] for op in allowed}) == len(allowed), "Duplicate Review operation ID")
    for op in allowed:
        require(
            active_sides(op)
            and all(
                path != "." and "\0" not in path and valid_scope_path(path)
                for path, _ in active_sides(op)
            ),
            "Invalid Review operation paths",
        )
    main = [op for op in allowed if op["role"] == "main"]
    tests = [op for op in allowed if op["role"] == "test"]
    return [*main, *tests], len(main or tests)


def prepare(
    run: ProcessRun,
    operations: object,
    thresholds: ReviewGrouping,
    snapshot_id: str,
    *,
    diff: str = "",
) -> SavedGrouping:
    """Pin the effective scope and thresholds once, before issuing any group."""
    if (existing := get(run)) is not None:
        require(existing["snapshot_id"] == snapshot_id, "Review grouping snapshot differs")
        return deepcopy(existing)
    thresholds = validate(SETTINGS, thresholds, "Invalid Review grouping thresholds")
    allowed, primary_count = _allowed_operations(operations)
    lines = sum(_churn(op) for op in allowed[:primary_count])
    saved: SavedGrouping = {
        "snapshot_id": snapshot_id,
        "thresholds": thresholds,
        "operations": allowed,
        "ranges": _actual_ranges(allowed, diff),
        "primary_count": primary_count,
        "changed_lines": lines,
        "required": (
            lines > thresholds["max_changed_lines"]
            or primary_count > thresholds["max_files_per_group"]
        ),
        "proposal_sha256": None,
        "groups": [],
        "seams": {},
        "reads": {},
        "searches": {},
        "checkpoints": {},
        "checkpoint_history": [],
        "results": {},
        "recheck": False,
    }
    run.state.facts[FACT] = saved
    return deepcopy(saved)


def _operation_rows(saved: SavedGrouping, numbers: Sequence[int]) -> list[dict[str, Any]]:
    return [
        {
            "number": number,
            **saved["operations"][number - 1],
            "changed_ranges": saved["ranges"][str(number)],
        }
        for number in numbers
    ]


def reading_catalog(run: ProcessRun) -> dict[str, Any]:
    saved = get(run)
    if saved is None:
        return {}
    primary_count = saved["primary_count"]
    return deepcopy(
        {
            "snapshot_id": saved["snapshot_id"],
            "thresholds": saved["thresholds"],
            "changed_lines": saved["changed_lines"],
            **({"recheck_fallback": reason} if (reason := saved.get("recheck_fallback")) else {}),
            "primary": _operation_rows(saved, range(1, primary_count + 1)),
            "context_tests": _operation_rows(
                saved, range(primary_count + 1, len(saved["operations"]) + 1)
            ),
        }
    )


def proposal_packet(run: ProcessRun) -> dict[str, Any] | None:
    saved = get(run)
    if saved is None or not saved["required"]:
        return None
    return {
        **reading_catalog(run),
        **deepcopy(
            {
                "groups": saved["groups"],
                "results": saved["results"],
                "seams": list(saved["seams"].values()),
                "checkpoints": list(saved["checkpoints"].values()),
            }
        ),
    }


def _merge_ranges(ranges: list[Lines], *, disjoint: bool) -> list[Lines]:
    result: list[Lines] = []
    for row in sorted(ranges, key=lambda value: (value["side"] == "new", value["start"])):
        require(row["start"] <= row["end"], "Invalid Review range order")
        previous = result[-1] if result and result[-1]["side"] == row["side"] else None
        if previous is not None and previous["end"] + 1 >= row["start"]:
            require(
                not disjoint or previous["end"] < row["start"],
                "Review operation ranges overlap",
            )
            previous["end"] = max(previous["end"], row["end"])
        else:
            result.append(row.copy())
    return result


def _validate_ranges(saved: SavedGrouping, proposal: ProposedGroup) -> dict[str, list[Lines]]:
    supplied = proposal.get("ranges", {})
    owned = {str(number) for number in proposal["operations"]}
    require(supplied.keys() <= owned, "Review range names an unassigned operation")
    for number, parts in supplied.items():
        require(
            bool(parts) and _merge_ranges(parts, disjoint=True) == saved["ranges"].get(number),
            f"Review ranges do not cover every changed line of operation {number}",
        )
    return supplied


def _check_capacity(saved: SavedGrouping, numbers: list[int]) -> None:
    limits = saved["thresholds"]
    require(len(numbers) <= limits["max_files_per_group"], "Review group exceeds file threshold")
    lines = sum(_churn(saved["operations"][number - 1]) for number in numbers)
    require(
        len(numbers) == 1 or lines <= limits["max_changed_lines"],
        "Review group exceeds changed-line threshold",
    )


def _group(
    saved: SavedGrouping,
    group_id: str,
    row: ProposedGroup,
    numbers: list[int],
    context: list[int],
    ranges: dict[str, list[Lines]],
) -> Group:
    _check_capacity(saved, numbers)
    return {
        "id": group_id,
        "operations": numbers,
        "question": row["question"],
        "expected_evidence": row["expected_evidence"],
        "context": [number for number in dict.fromkeys(context) if number not in numbers],
        "ranges": {
            str(number): deepcopy(ranges.get(str(number), saved["ranges"][str(number)]))
            for number in numbers
        },
        "risk": row.get("risk"),
    }


def _partition(
    saved: SavedGrouping, proposal: Proposal
) -> tuple[list[Group], dict[int, list[str]], list[Seam]]:
    count = saved["primary_count"]
    groups: list[Group] = []
    owners: dict[int, str] = {}
    original: dict[int, list[str]] = {}
    seams: list[Seam] = []
    for index, row in enumerate(proposal["groups"], 1):
        require(all(number <= count for number in row["operations"]), "Unknown primary operation")
        require(
            all(number <= len(saved["operations"]) for number in row.get("context", [])),
            "Unknown Review context operation",
        )
        ranges = _validate_ranges(saved, row)
        numbers = list(dict.fromkeys(row["operations"]))
        repeated = [number for number in numbers if number in owners]
        require(
            not any(str(number) in ranges for number in repeated)
            and not any(
                count > 1 and str(number) in ranges
                for number, count in Counter(row["operations"]).items()
            ),
            "Review range has an ambiguous primary assignment",
        )
        numbers = [number for number in numbers if number not in owners]
        related = list(dict.fromkeys(owners[number] for number in repeated))
        if numbers:
            group_id = f"group-{len(groups) + 1}"
            groups.append(
                _group(saved, group_id, row, numbers, [*row.get("context", []), *repeated], ranges)
            )
            owners.update(dict.fromkeys(numbers, group_id))
            related.append(group_id)
        elif related:
            seams.append(
                {
                    "id": f"duplicate-group-{index}",
                    "question": row["question"],
                    "groups": related,
                    "dependencies": list(dict.fromkeys([*repeated, *row.get("context", [])])),
                    "consumer_query": None,
                    "expected_evidence": row["expected_evidence"],
                    "risk": row.get("risk"),
                }
            )
        original[index] = related
    for number in range(1, count + 1):
        if number not in owners:
            row = {
                "operations": [number],
                "question": f"Check Review operation {number} against the accepted requirements.",
                "expected_evidence": "Cite the changed behavior and affected consumer or test.",
            }
            groups.append(_group(saved, f"group-{len(groups) + 1}", row, [number], [], {}))
    return groups, original, seams


def _normalize_seams(
    saved: SavedGrouping, proposal: Proposal, original: dict[int, list[str]], seams: list[Seam]
) -> dict[str, Seam]:
    result = {seam["id"]: seam for seam in seams}
    for row in proposal.get("seams", []):
        seam_id = row["id"]
        require(seam_id not in result, "Duplicate Review seam ID")
        require(all(number in original for number in row["groups"]), "Unknown Review seam group")
        deps = row.get("operation_dependencies", [])
        require(
            all(number <= len(saved["operations"]) for number in deps),
            "Unknown Review seam dependency",
        )
        result[seam_id] = {
            "id": seam_id,
            "question": row["question"],
            "groups": list(
                dict.fromkeys(group for number in row["groups"] for group in original[number])
            ),
            "dependencies": list(dict.fromkeys(deps)),
            "consumer_query": row.get("consumer_query"),
            "expected_evidence": row.get("expected_evidence"),
            "risk": row.get("risk"),
        }
    return result


def accept_layout(run: ProcessRun, proposal: object) -> list[Group]:
    saved = state(run)
    require(saved["required"], "Review scope fits one ticket")
    value = validate(PROPOSAL, proposal, "Invalid Review group proposal")
    identity = graph_identity(value)
    if saved["proposal_sha256"] is not None:
        require(saved["proposal_sha256"] == identity, "Review group proposal is already accepted")
        return deepcopy(saved["groups"])
    groups, original, duplicates = _partition(saved, value)
    seams = _normalize_seams(saved, value, original, duplicates)
    saved["groups"] = groups
    saved["seams"] = seams
    saved["proposal_sha256"] = identity
    return deepcopy(groups)


def assignment(run: ProcessRun, group_id: str) -> Group:
    group = next((row for row in state(run)["groups"] if row["id"] == group_id), None)
    require(group is not None, "Unknown Review group")
    assert group is not None
    return group


def pending(run: ProcessRun) -> list[str]:
    saved = get(run)
    if saved is None:
        return []
    return [
        row["id"]
        for row in saved["groups"]
        if (result := saved["results"].get(row["id"])) is None or result["status"] != "complete"
    ]


def _open_seams(saved: SavedGrouping) -> list[str]:
    return [
        key
        for key in saved["seams"]
        if (result := saved["checkpoints"].get(key)) is None or result["outcome"] == "open"
    ]


def status(run: ProcessRun) -> dict[str, Any] | None:
    saved = get(run)
    if saved is None or not saved["groups"]:
        return None
    outstanding = pending(run)
    total = len(saved["groups"])
    completed = total - len(outstanding)
    if saved["recheck"]:
        text = f"Повторное ревью — проверено групп: {completed} из {total}"
    else:
        verb = {1: "Проверена", 2: "Проверены", 3: "Проверены", 4: "Проверены"}
        form = completed % 10 if not 11 <= completed % 100 <= 14 else 0
        text = f"{verb.get(form, 'Проверено')} {completed} из {total} групп"
    return {
        "total": total,
        "completed": completed,
        "pending": outstanding,
        "open_seams": _open_seams(saved),
        "text": text,
    }


def closure_errors(run: ProcessRun) -> list[str]:
    saved = get(run)
    if saved is None:
        return []
    if saved["required"] and saved["proposal_sha256"] is None:
        return ["Review group layout is outstanding"]
    return [
        *(f"Review group {key} is outstanding" for key in pending(run)),
        *(f"Review seam {key} is outstanding" for key in _open_seams(saved)),
        *(
            f"Review question {key} is outstanding"
            for key, item in saved["checkpoints"].items()
            if key not in saved["seams"] and item["outcome"] == "open"
        ),
    ]


def permitted_numbers(run: ProcessRun, group_id: str) -> list[int]:
    saved = state(run)
    if group_id == "main":
        return list(range(1, len(saved["operations"]) + 1))
    group = assignment(run, group_id)
    return [*group["operations"], *group["context"]]


def checkpoints(run: ProcessRun) -> list[Checkpoint]:
    saved = get(run)
    return deepcopy(list(saved["checkpoints"].values())) if saved is not None else []


def ticket(
    run: ProcessRun, group_id: str, attempt: str, rule_package: dict[str, Any]
) -> dict[str, Any]:
    saved = state(run)
    group = assignment(run, group_id)
    require(
        rule_package.get("snapshot_id", saved["snapshot_id"]) == saved["snapshot_id"],
        "Review group rule package differs from its snapshot",
    )
    numbers = permitted_numbers(run, group_id)
    sides = {side for number in numbers for side in active_sides(saved["operations"][number - 1])}
    matches = [
        row for row in rule_package.get("matches", []) if (row["path"], row["side"]) in sides
    ]
    rules: dict[str, Any] = {
        key: rule_package[key]
        for key in ("binary", "layers", "calls", "policy_id", "snapshot_id")
        if key in rule_package
    }
    rules.update(
        matches=matches,
        texts={row["text_sha256"]: rule_package["texts"][row["text_sha256"]] for row in matches},
        errors={},
    )
    seams = [item for item in saved["seams"].values() if group_id in item["groups"]]
    checkpoints = [
        row
        for key, row in saved["checkpoints"].items()
        if row["group_id"] == group_id or key in {seam["id"] for seam in seams}
    ]
    return deepcopy(
        {
            "snapshot_id": saved["snapshot_id"],
            "attempt": attempt,
            "assignment": group,
            "operations": _operation_rows(saved, numbers),
            "context_test_numbers": list(
                range(saved["primary_count"] + 1, len(saved["operations"]) + 1)
            ),
            "seams": seams,
            "checkpoints": checkpoints,
            "previous_result": saved["results"].get(group_id),
            "rule_package": rules,
        }
    )


def _covers(need: list[Lines], delivered: list[Lines]) -> bool:
    actual = _merge_ranges(delivered, disjoint=False)
    return all(
        any(
            item["side"] == line["side"]
            and item["start"] <= line["start"] <= line["end"] <= item["end"]
            for item in actual
        )
        for line in need
    )


def _result_evidence(saved: SavedGrouping, group: Group, result: GroupResult) -> None:
    payload = result.get("inspected", [])
    require(
        len(set(payload)) == len(payload)
        and all(number in group["operations"] for number in payload),
        "Review result has invalid inspected operation numbers",
    )
    reads = []
    for key in result["evidence"]:
        if key in saved["reads"]:
            read = saved["reads"][key]
            require(
                read["group_id"] in {group["id"], "main"}
                and read["operation"] in [*group["operations"], *group["context"]],
                "Review evidence belongs to another group",
            )
            reads.append(read)
        else:
            search = saved["searches"].get(key)
            require(
                search is not None and search["group_id"] in {group["id"], "main"},
                "Unknown Review group evidence",
            )
    if result["status"] == "partial":
        return
    for number in group["operations"]:
        needed = group["ranges"][str(number)]
        delivered = [span for row in reads if row["operation"] == number for span in row["ranges"]]
        require(
            _covers(needed, delivered) if needed else number in payload,
            f"Review group is missing inspected evidence for operation {number}",
        )


def accept_result(run: ProcessRun, group_id: str, attempt: str, result: object) -> GroupResult:
    saved, group = state(run), assignment(run, group_id)
    value = validate(RESULT, result, "Invalid Review group result")
    require(
        value["snapshot_id"] == saved["snapshot_id"]
        and value["group_id"] == group_id
        and value["attempt"] == attempt,
        "Review result differs from its snapshot, group or attempt",
    )
    previous = saved["results"].get(group_id)
    if previous and previous["status"] == "complete":
        require(previous == value, "Review group already has a different accepted result")
    else:
        _result_evidence(saved, group, value)
        saved["results"][group_id] = value
    return deepcopy(value)


def _checkpoint_ranges(
    run: ProcessRun,
    group_id: str,
    required: list[NeededLines],
    reads: list[ReadReceipt | None] | None,
) -> None:
    numbers = permitted_numbers(run, group_id)
    saved = state(run)
    for needed in required:
        operation, side = needed["operation"], needed["side"]
        require(
            operation in numbers
            and saved["operations"][operation - 1][side] is not None
            and needed["start"] <= needed["end"],
            "Review checkpoint has an invalid required reading range",
        )
        if reads is not None:
            available = [
                item
                for row in reads
                if row is not None and row["operation"] == operation
                for item in row["ranges"]
            ]
            require(_covers([needed], available), "Review question still needs its source range")


def record_checkpoint(run: ProcessRun, group_id: str, value: object) -> Checkpoint:
    saved = state(run)
    if group_id != "main":
        assignment(run, group_id)
    row = validate(CHECKPOINT, value, "Invalid Review checkpoint")
    key = row["question_id"]
    require(
        row["snapshot_id"] == saved["snapshot_id"] and row["group_id"] == group_id,
        "Review checkpoint differs from its snapshot or assignment",
    )
    identity = graph_identity(row)
    if identity in saved["checkpoint_history"]:
        return deepcopy(row)
    if seam := saved["seams"].get(key):
        require(
            group_id == "main" and row["question"] == seam["question"],
            "Only the main Reviewer can checkpoint the assigned seam question",
        )
    if previous := saved["checkpoints"].get(key):
        require(
            (previous["group_id"], previous["question"]) == (group_id, row["question"]),
            "Review checkpoint ID already belongs to another question",
        )
    require(
        row["outcome"] != "open" or row.get("next_check"),
        "An open Review checkpoint needs its next check",
    )
    local = [
        item
        for item in row["evidence"]
        if not (
            group_id == "main" and grouping_owner.observation(run, item, key, saved["snapshot_id"])
        )
    ]
    observed_by_owner = len(local) != len(row["evidence"])
    reads: list[ReadReceipt | None] = [saved["reads"].get(item) for item in local]
    searches: list[SearchReceipt | None] = [saved["searches"].get(item) for item in local]
    records = [read or search for read, search in zip(reads, searches, strict=True)]
    require(
        all(
            item is not None and (group_id == "main" or item["group_id"] in {group_id, "main"})
            for item in records
        ),
        "Review checkpoint has unavailable evidence",
    )
    needed = row.get("required_ranges", [])
    _checkpoint_ranges(run, group_id, needed, reads if row["outcome"] != "open" else None)
    if previous and previous.get("required_ranges"):
        require(
            needed == previous["required_ranges"],
            "Review checkpoint cannot change an accepted reading requirement",
        )
    if row["outcome"] != "open":
        require(
            observed_by_owner
            or any(item and item["ranges"] for item in reads)
            or any(item and item["status"] == "complete" for item in searches),
            "A resolved Review checkpoint needs an observed range, completed search or "
            "applicable owner observation",
        )
        if seam and (query := seam["consumer_query"]):
            require(
                any(
                    item
                    and item["pattern"] == query
                    and item["scope"] == "allowed"
                    and item["status"] == "complete"
                    for item in searches
                ),
                "Review consumer question needs a complete search of the allowed snapshot",
            )
    saved["checkpoints"][key] = row
    saved["checkpoint_history"].append(identity)
    return deepcopy(row)


def _number_map(saved: SavedGrouping) -> dict[str, int]:
    return {op["id"]: index for index, op in enumerate(saved["operations"], 1)}


def _same_operations(
    old: SavedGrouping, current: SavedGrouping, old_ids: dict[str, int], ids: dict[str, int]
) -> bool:
    def sides(item: Operation) -> tuple[str, str, str | None, str | None]:
        return item["role"], item["kind"], item["old"], item["new"]

    return old_ids.keys() == ids.keys() and all(
        sides(old["operations"][old_number - 1]) == sides(current["operations"][ids[key] - 1])
        and (old_number <= old["primary_count"]) == (ids[key] <= current["primary_count"])
        for key, old_number in old_ids.items()
    )


def _accepted_catalog(saved: SavedGrouping) -> GroupCatalog | None:
    catalog = saved.get("catalog")
    if catalog is None:
        if saved["recheck"]:
            return None
        catalog = {"groups": saved["groups"], "seams": saved["seams"]}
    groups = catalog["groups"]
    ids = {item["id"] for item in groups}
    assigned = sorted(number for item in groups for number in item["operations"])
    known = set(range(1, len(saved["operations"]) + 1))
    if (
        len(ids) != len(groups)
        or assigned != list(range(1, saved["primary_count"] + 1))
        or any(not item["operations"] or not known.issuperset(item["context"]) for item in groups)
        or any(
            not seam["groups"]
            or not ids.issuperset(seam["groups"])
            or not known.issuperset(seam["dependencies"])
            for seam in catalog["seams"].values()
        )
    ):
        return None
    return catalog


def _recheck_groups(catalog: GroupCatalog, changes: set[int]) -> tuple[set[str], set[str]]:
    affected = {
        row["id"]
        for row in catalog["groups"]
        if changes.intersection([*row["operations"], *row["context"]])
    }
    seams = {
        key
        for key, seam in catalog["seams"].items()
        if affected.intersection(seam["groups"]) or changes.intersection(seam["dependencies"])
    }
    for key in seams:
        affected.update(catalog["seams"][key]["groups"])
    return affected, seams


def _remap_group(current: SavedGrouping, group: Group, numbers: dict[int, int]) -> Group:
    operations = [numbers[number] for number in group["operations"]]
    proposal: ProposedGroup = {
        "operations": operations,
        "question": group["question"],
        "expected_evidence": group["expected_evidence"],
    }
    if risk := group["risk"]:
        proposal["risk"] = risk
    return _group(
        current,
        group["id"],
        proposal,
        operations,
        [numbers[number] for number in group["context"]],
        {},
    )


def _remap_catalog(
    current: SavedGrouping, catalog: GroupCatalog, numbers: dict[int, int]
) -> GroupCatalog:
    return {
        "groups": [_remap_group(current, row, numbers) for row in catalog["groups"]],
        "seams": {
            key: {**seam, "dependencies": [numbers[number] for number in seam["dependencies"]]}
            for key, seam in catalog["seams"].items()
        },
    }


def _recheck_checkpoints(
    old: SavedGrouping, current: SavedGrouping, groups: list[Group], changes: set[int]
) -> dict[str, Checkpoint]:
    assignments = {group["id"] for group in groups} | {"main"}
    changed_paths = {
        path for number in changes for path, _ in active_sides(old["operations"][number - 1])
    }
    reopened: dict[str, Checkpoint] = {}
    for key, item in old["checkpoints"].items():
        if key in old["seams"] or item["group_id"] not in assignments:
            continue
        reads = {
            read["operation"]
            for evidence in item["evidence"]
            if (read := old["reads"].get(evidence)) is not None
        }
        searches = {
            path
            for evidence in item["evidence"]
            if (search := old["searches"].get(evidence)) is not None
            for path in search["paths"]
        }
        if not (changes.intersection(reads) or changed_paths.intersection(searches)):
            continue
        reopened[key] = {
            "snapshot_id": current["snapshot_id"],
            "group_id": item["group_id"],
            "question_id": key,
            "question": item["question"],
            "outcome": "open",
            "reason": "The source underlying this question changed on the new snapshot.",
            "evidence": [],
            "next_check": "Check the current behavior and record the fresh evidence.",
        }
    return reopened


def recheck_layout(
    run: ProcessRun,
    previous: ProcessRun,
    *,
    same_policy: bool,
    equivalent_operations: set[str],
) -> bool:
    """Assign a repair subset after the caller proves policy and operation equivalence."""
    old, current = get(previous), state(run)
    if (
        not same_policy
        or old is None
        or not old["groups"]
        or closure_errors(previous)
        or old["snapshot_id"] == current["snapshot_id"]
        or old["thresholds"] != current["thresholds"]
        or current["proposal_sha256"] is not None
    ):
        return False
    old_ids, new_ids = _number_map(old), _number_map(current)
    if not _same_operations(old, current, old_ids, new_ids):
        return False
    catalog = _accepted_catalog(old)
    if catalog is None:
        current["recheck_fallback"] = "The prior Review lacks a complete group and seam catalog."
        return False
    changed = {number for key, number in old_ids.items() if key not in equivalent_operations}
    group_ids, seam_ids = _recheck_groups(catalog, changed)
    assigned = {
        number
        for group in catalog["groups"]
        if group["id"] in group_ids
        for number in group["operations"]
    }
    # Group completion requires receipts for primary operations. A changed
    # context-only operation cannot inherit coverage through a group reference.
    if not changed:
        return False
    if not changed <= assigned:
        current["recheck_fallback"] = "A changed operation has no inherited primary assignment."
        return False

    new_number = {number: new_ids[key] for key, number in old_ids.items()}
    try:
        catalog = _remap_catalog(current, catalog, new_number)
    except ValueError:
        current["recheck_fallback"] = "The inherited group catalog does not fit the current limits."
        return False
    applicable = [row for row in catalog["groups"] if row["id"] in group_ids]
    current["catalog"] = catalog
    current["groups"] = applicable
    current["seams"] = {key: seam for key, seam in catalog["seams"].items() if key in seam_ids}
    current["checkpoints"] = _recheck_checkpoints(old, current, applicable, changed)
    current["proposal_sha256"] = graph_identity(
        {"previous_snapshot": old["snapshot_id"], "groups": applicable}
    )
    current["required"] = True
    current["recheck"] = True
    return True
