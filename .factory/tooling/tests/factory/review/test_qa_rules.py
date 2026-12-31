"""Data-only QA validation and finding retention rules."""

from __future__ import annotations

import pytest

from factory.review.protocol.qa import apply_qa
from factory.review.protocol.shapes import Finding, Identity, NormalizedFinding

SOURCE_PATH = "lib/value.dart"
GATE = "runtime.current-value"


def _read_source(path: str, side: str) -> str:
    return {(SOURCE_PATH, "new"): "return currentValue;\n"}[path, side]


def _finding(finding_id: str, description: str) -> Finding:
    return {
        "finding_id": finding_id,
        "gate_id": GATE,
        "path": SOURCE_PATH,
        "line": 1,
        "rule": "Return the current value",
        "description": description,
        "fix": "Read the value after the update.",
        "severity": "high",
        "confidence": "high",
        "evidence": [{"kind": "source", "path": SOURCE_PATH, "line": 1, "side": "new"}],
    }


def _lens_finding(finding_id: str, description: str) -> NormalizedFinding:
    # test_two_same_line_free_form_findings_stay_distinct witnesses the real lens/QA boundary.
    finding = _finding(finding_id, description)
    return {
        "finding_id": finding["finding_id"],
        "gate_id": finding["gate_id"],
        "path": finding["path"],
        "line": finding["line"],
        "rule": finding["rule"],
        "description": finding["description"],
        "fix": finding["fix"],
        "severity": finding["severity"],
        "confidence": finding["confidence"],
        "evidence": finding["evidence"],
        "found_by": ["runtime-safety"],
        "source_ids": [finding_id],
    }


def _merge(**changes: object) -> dict[str, object]:
    return {
        "source_ids": ["RUN-1", "RUN-2"],
        "reason": "Two reports describe the same stale value.",
        "finding": {**_finding("QA-1", "The old value survives an update."), **changes},
    }


def _review(
    findings: list[NormalizedFinding], **decisions: object
) -> tuple[list[NormalizedFinding], list[str]]:
    identity: Identity = {
        "schema_version": "5",
        "review_id": "review-qa-rules",
        "mode": "feature",
        "base_sha": None,
        "head_sha": "a" * 40,
        "scope_hash": "b" * 64,
        "snapshot_id": "c" * 64,
    }
    retained, _, errors, _, _, _ = apply_qa(
        {**identity, "code_verdict": "NEEDS_WORK", **decisions},
        findings,
        {**identity, "scope_files": [SOURCE_PATH], "context": {"requirements": [{"id": "AC1"}]}},
        {"read_source": _read_source, "feature_sources_valid": True},
        {"tests": 1},
        {"runtime-safety": [GATE]},
    )
    return retained, errors


def _two_high_findings() -> list[NormalizedFinding]:
    return [
        _lens_finding("RUN-1", "An update returns the old value."),
        _lens_finding("RUN-2", "A read observes a stale value after the update."),
    ]


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    ("requirement", "citation", "problem"),
    [
        ("AC1", {"kind": "requirement", "requirement_id": "AC1"}, "primary evidence"),
        ("other", {"kind": "tool", "tool_id": "tests", "command_index": 0}, "accepted requirement"),
        ("AC1", {"kind": "tool", "tool_id": "tests", "command_index": 1}, "outside validated"),
        ("AC1", {"kind": "tool", "tool_id": "tests", "command_index": 0}, None),
    ],
)
def test_qa_effect_evidence_is_validated_in_the_protocol(
    requirement: str, citation: dict[str, object], problem: str | None
) -> None:
    effect = {
        "description": "Read after update",
        "requirement_id": requirement,
        "evidence": [citation],
    }
    _, errors = _review([], effects=[effect])
    if problem:
        assert len(errors) == 1
        assert errors[0].startswith("qa: effects") and problem in errors[0]
    else:
        assert errors == []


@pytest.mark.level("unit")
def test_valid_manual_merge_replaces_both_high_findings() -> None:
    retained, errors = _review(_two_high_findings(), manual_merges=[_merge()])

    assert errors == []
    assert [(item["finding_id"], item["severity"]) for item in retained] == [("QA-1", "high")]
    assert retained[0]["source_ids"] == ["RUN-1", "RUN-2"]


def _assert_rejects_qa_with_both_high_findings(expected_error: str, **decisions: object) -> None:
    retained, errors = _review(_two_high_findings(), **decisions)

    assert len(errors) == 1, errors
    assert errors[0].startswith(expected_error), errors
    assert sorted((item["finding_id"], item["severity"]) for item in retained) == [
        ("RUN-1", "high"),
        ("RUN-2", "high"),
    ]


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    ("field", "invalid", "expected_error"),
    [
        pytest.param("code_verdict", {}, "Invalid qa: code_verdict:", id="verdict"),
        pytest.param(
            "severity_overrides",
            [{"finding_id": {}, "severity": "high", "reason": "Confirmed impact."}],
            "Invalid qa severity override: finding_id:",
            id="override-finding-id",
        ),
        pytest.param(
            "severity_overrides",
            [{"finding_id": "RUN-1", "severity": {}, "reason": "Confirmed impact."}],
            "Invalid qa severity override: severity:",
            id="override-severity",
        ),
        pytest.param(
            "added_findings",
            [{**_finding("QA-1", "An update fails to refresh the value."), "gate_id": {}}],
            "qa: added_finding[0] gate not in current registry",
            id="added-gate",
        ),
    ],
)
def test_malformed_qa_keeps_high_findings(field: str, invalid: object, expected_error: str) -> None:
    _assert_rejects_qa_with_both_high_findings(expected_error, **{field: invalid})


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    ("field", "invalid", "expected_error"),
    [
        pytest.param("gate_id", {}, "Invalid qa manual merge: finding.gate_id:", id="gate"),
        pytest.param(
            "confidence", {}, "Invalid qa manual merge: finding.confidence:", id="confidence"
        ),
        pytest.param(
            "evidence",
            [{"kind": "source", "path": SOURCE_PATH, "line": 1, "side": {}}],
            "qa: manual merge Invalid evidence: source.side:",
            id="source-side",
        ),
        pytest.param(
            "evidence",
            [{"kind": "tool", "tool_id": {}, "command_index": 0}],
            "qa: manual merge Invalid evidence: tool.tool_id:",
            id="tool-id",
        ),
        pytest.param(
            "evidence",
            [{"kind": "requirement", "requirement_id": {}}],
            "qa: manual merge Invalid evidence: requirement.requirement_id:",
            id="requirement-id",
        ),
        pytest.param(
            "evidence",
            [{"kind": "inspection", "path": {}, "line": 1}],
            "qa: manual merge Invalid evidence: inspection.path:",
            id="inspection-path",
        ),
    ],
)
def test_malformed_merge_keeps_high_findings(
    field: str, invalid: object, expected_error: str
) -> None:
    _assert_rejects_qa_with_both_high_findings(
        expected_error, manual_merges=[_merge(**{field: invalid})]
    )


@pytest.mark.level("unit")
def test_qa_addition_without_fix_keeps_valid_addition() -> None:
    valid = _finding("QA-1", "The new guard admits stale entries.")
    malformed = _finding("QA-2", "A retry loses data.")
    # The malformed wire payload deliberately lacks a required Finding key.
    without_fix = {key: value for key, value in malformed.items() if key != "fix"}

    retained, errors = _review([], added_findings=[valid, without_fix])

    assert len(errors) == 1, errors
    assert errors[0].startswith("qa: added_finding[1] Invalid finding: fix:"), errors
    assert [(item["finding_id"], item["found_by"]) for item in retained] == [("QA-1", ["qa"])]


@pytest.mark.level("unit")
def test_qa_addition_outside_scope_is_rejected() -> None:
    outside = {
        **_finding("QA-2", "A retry in unreviewed code loses data."),
        "path": "outside.dart",
        "evidence": [{"kind": "source", "path": "outside.dart", "line": 1, "side": "new"}],
    }

    retained, errors = _review([], added_findings=[outside])

    assert errors == ["qa: added_finding[0] finding path outside scope"]
    assert retained == []


@pytest.mark.level("unit")
def test_qa_addition_collision_keeps_lens_description_and_source() -> None:
    retained, errors = _review(
        [_lens_finding("RUN-1", "The lens found a stale value.")],
        added_findings=[_finding("RUN-1", "QA found a different failure.")],
    )

    assert errors == ["qa: added_finding[0] finding_id collides with retained finding"]
    assert [(item["finding_id"], item["description"], item["found_by"]) for item in retained] == [
        ("RUN-1", "The lens found a stale value.", ["runtime-safety"])
    ]


@pytest.mark.level("unit")
def test_duplicate_qa_addition_keeps_first_description_and_source() -> None:
    retained, errors = _review(
        [],
        added_findings=[
            _finding("QA-1", "The new guard admits stale entries."),
            _finding("QA-1", "A retry loses data."),
        ],
    )

    assert errors == ["qa: added_finding[1] finding_id collides with retained finding"]
    assert [(item["finding_id"], item["description"], item["found_by"]) for item in retained] == [
        ("QA-1", "The new guard admits stale entries.", ["qa"])
    ]
