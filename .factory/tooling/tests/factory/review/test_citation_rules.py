"""Review citation and retry decisions on controlled reports and source text."""

from typing import Any

import pytest

from factory.review.cycle_runtime import PendingCitations, _validate_main_direction, quote_counts
from factory.review.protocol.shapes import Identity, NormalizedFinding
from factory.runtime.workflow_core import Invalid

SOURCE = "lib/value.dart"
RUNTIME = "runtime-safety"
RUNTIME_GATE = "RUNTIME-VALUE"
RUNTIME_SECOND_GATE = "RUNTIME-RECOVERY"
DESCRIPTION = "The increment uses stale state."
QUOTE = "value += 1;"
MISMATCH = "source citation does not match the quoted line range on the pinned side"
CLARIFY = "Clarify the citation for finding RUN-1 in runtime-safety"
IDENTITY: Identity = {
    "schema_version": "5",
    "review_id": "review-citation-rules",
    "mode": "feature",
    "base_sha": None,
    "head_sha": "a" * 40,
    "scope_hash": "b" * 64,
    "snapshot_id": "c" * 64,
}


def _read_source(path: str, side: str) -> str:
    return {(SOURCE, "new"): "value += 1;\n"}[path, side]


def _report(*, line: int = 1) -> dict[str, Any]:
    source = {"kind": "source", "path": SOURCE, "line": 1, "side": "new"}
    citation = {**source, "line": line, "quote": QUOTE}
    return {
        **IDENTITY,
        "lens": RUNTIME,
        "done_signal": "COMPLETE",
        "gates": [
            {"gate_id": RUNTIME_GATE, "status": "FINDING", "evidence": [source]},
            {"gate_id": RUNTIME_SECOND_GATE, "status": "PASS", "evidence": [source]},
        ],
        "findings": [
            {
                "finding_id": "RUN-1",
                "gate_id": RUNTIME_GATE,
                "path": SOURCE,
                "line": line,
                "rule": "Use current state before incrementing",
                "description": DESCRIPTION,
                "fix": "Read current state before the increment.",
                "severity": "high",
                "confidence": "high",
                "evidence": [citation, {**citation, "kind": "inspection"}],
            }
        ],
    }


def _validate(
    report: dict[str, Any],
    history: list[dict[str, Any]] | None = None,
    pending: PendingCitations | None = None,
) -> tuple[dict[str, Any], list[NormalizedFinding], list[str], PendingCitations]:
    # The corresponding ReviewRunTests scenarios exercise the real pinned source and history.
    return _validate_main_direction(
        report,
        [] if history is None else history,
        {**IDENTITY, "scope_files": [SOURCE]},
        {"read_source": _read_source, "feature_sources_valid": True},
        {},
        {RUNTIME: [RUNTIME_GATE, RUNTIME_SECOND_GATE]},
        {} if pending is None else pending,
    )


@pytest.mark.level("unit")
@pytest.mark.parametrize("retry", ["omitted", "source-stripped", "corrected"])
def test_pending_citations_require_both_verified_kinds(retry: str) -> None:
    previous, confirmed, errors, pending = _validate(_report(line=2))
    assert confirmed == []
    assert errors[0] == f"lens runtime-safety: finding[0] {MISMATCH} (side=new, {SOURCE!r}:2)"
    assert errors[-1] == CLARIFY
    required = {"RUN-1": {"source": 1, "inspection": 1}}
    assert pending == required

    report = _report()
    if retry == "omitted":
        report["findings"] = []
        report["gates"][0]["status"] = "PASS"
    elif retry == "source-stripped":
        del report["findings"][0]["evidence"][0]["quote"]
    _, confirmed, errors, remaining = _validate(report, [previous], pending)

    assert [row["finding_id"] for row in confirmed] == ([] if retry == "omitted" else ["RUN-1"])
    if retry == "corrected":
        assert confirmed[0]["line"] == 1
        assert errors == []
        assert remaining == {}
    else:
        assert errors == [CLARIFY]
        assert remaining == required
    assert pending == required


@pytest.mark.level("unit")
def test_gate_error_locates_the_rejected_quote_among_multiple_sources() -> None:
    report = _report()
    gate = report["gates"][1]
    quote = {**gate["evidence"][0], "quote": "value -= 1;"}
    gate["evidence"].append(quote)
    _, _, errors, pending = _validate(report)

    assert errors == [
        f"lens {RUNTIME}: gate {RUNTIME_SECOND_GATE}: {MISMATCH} (side=new, {SOURCE!r}:1)"
    ]
    assert pending == {}
    quote["quote"] = QUOTE
    assert _validate(report)[2] == []


@pytest.mark.level("unit")
def test_validated_finding_restores_its_gate_and_rejects_rewrite() -> None:
    report = _report()
    report["gates"].pop()
    previous, confirmed, errors, pending = _validate(report)
    assert errors == ["lens runtime-safety: missing gates ['RUNTIME-RECOVERY']"]
    assert [row["finding_id"] for row in confirmed] == ["RUN-1"]
    assert pending == {}

    omitted = _report()
    omitted["findings"] = []
    omitted["gates"][0]["status"] = "PASS"
    retained, confirmed, errors, remaining = _validate(omitted, [previous], pending)

    assert errors == []
    assert remaining == {}
    assert retained["gates"][0]["status"] == "FINDING"
    assert [(row["finding_id"], row["description"]) for row in confirmed] == [
        ("RUN-1", DESCRIPTION)
    ]

    rewritten = _report()
    rewritten["findings"][0]["description"] = "The increment behaves differently."
    with pytest.raises(Invalid, match="Review retry cannot rewrite a validated finding"):
        _validate(rewritten, [previous], pending)


@pytest.mark.level("unit")
def test_foreign_identity_cannot_create_a_pending_citation() -> None:
    wrong_snapshot = _report(line=2)
    wrong_snapshot["head_sha"] = "d" * 40
    _, confirmed, errors, pending = _validate(wrong_snapshot)

    assert errors[0] == "lens runtime-safety: identity mismatch for head_sha"
    assert MISMATCH not in " ".join(errors)
    assert confirmed == []
    assert pending == {}


@pytest.mark.level("unit")
def test_quote_counts_keep_only_distinct_locations_per_kind() -> None:
    source = {"kind": "source", "path": SOURCE, "side": "new", "line": 1, "quote": QUOTE}
    inspection = {**source, "kind": "inspection"}
    assert quote_counts(
        [
            source,
            {**source, "quote": "value +="},
            {**source, "path": "lib/other.dart"},
            {**source, "side": "old"},
            {**source, "line": 2},
            inspection,
            {key: value for key, value in inspection.items() if key != "side"},
            {"kind": "inspection", "path": SOURCE, "line": 3},
            {**source, "kind": "requirement"},
        ]
    ) == {"source": 4, "inspection": 1}
