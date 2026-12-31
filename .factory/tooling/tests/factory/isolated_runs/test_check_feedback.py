"""Native report feedback identifies malformed check fields without values."""

import json
import socket
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from factory.isolated_runs import macos_worker
from factory.runtime.implement_runtime import _receive_macos_report, _report_rejection
from factory.runtime.reports.review_findings import consistent
from factory.runtime.state_io import DRAFT, parse_report


def _draft() -> dict[str, object]:
    return {
        "run_id": "run",
        "dispatch_id": "dispatch",
        "node_id": "review",
        "source_hash": "source",
        "terminal": True,
        "outcome": "FAIL",
        "summary": "summary",
        "stage_result": "NEEDS_WORK",
        "checks": [{"id": "check", "kind": "observation", "result": "FAIL", "evidence": "proof"}],
        "review_checks": [{"id": "criterion", "result": "PASS", "evidence": "proof"}],
    }


@pytest.mark.level("integration")
def test_blocked_attempt_rejected_before_pending(tmp_path: Path) -> None:
    draft = _draft()
    draft.update(
        outcome="BLOCKED",
        stage_result="BLOCKED_VERIFY",
        unsuccessful_attempt={
            "attempted_work": "read help",
            "unmet_requirement": "verify default",
            "evidence": "private details",
        },
    )
    pending = tmp_path / "pending"
    response = _receive_macos_report(
        MagicMock(), MagicMock(), pending, draft, [], None, deadline=float("inf")
    )
    assert response["code"] == "invalid_attempt"
    assert "private details" not in str(response)
    assert not pending.exists()
    report = parse_report({**draft, "task_id": "task", "slice_id": "slice", "files": {}})
    with pytest.raises(ValueError) as invalid:
        consistent(report)
    assert _report_rejection(invalid.value) == response["code"]


@pytest.mark.level("integration")
@pytest.mark.parametrize(
    ("checks", "review", "expected"),
    [
        (["secret-check"], "proof", ["checks:0:evidence"]),
        ("proof", ["secret-review"], ["review_checks:0:evidence"]),
        (["secret-check"], ["secret-review"], ["checks:0:evidence", "review_checks:0:evidence"]),
        ("proof", "  ", ["review_checks:0:evidence"]),
    ],
)
def test_invalid_evidence_is_identified_before_persistence(
    checks: object, review: object, expected: list[str], tmp_path: Path
) -> None:
    draft = _draft()
    draft["checks"] = [{"id": "check", "evidence": checks}]
    draft["review_checks"] = [{"id": "criterion", "result": "PASS", "evidence": review}]
    pending = tmp_path / "pending.json"
    response = _receive_macos_report(
        MagicMock(), MagicMock(), pending, draft, [], None, deadline=float("inf")
    )
    assert response["code"] == "check_fields"
    assert response["missing"] == expected
    assert not pending.exists()
    assert "secret" not in str(response)


@pytest.mark.level("integration")
@pytest.mark.parametrize("result", ["FAIL", "secret-tag", None])
def test_invalid_review_result_names_allowed_tags(result: str | None, tmp_path: Path) -> None:
    draft = _draft()
    check = {"id": "criterion", "evidence": "proof"}
    if result is not None:
        check["result"] = result
    draft["review_checks"] = [check]
    response = _receive_macos_report(
        MagicMock(), MagicMock(), tmp_path / "pending", draft, [], None, deadline=float("inf")
    )
    assert response["code"] == "check_fields"
    assert response["missing"] == ["review_checks:0:result"]
    if result is not None:
        assert result not in str(response)


@pytest.mark.level("integration")
@pytest.mark.parametrize("has_result", [False, True])
def test_check_status_is_rejected_with_the_correct_key(has_result: bool, tmp_path: Path) -> None:
    check = {"id": "view", "kind": "observation", "status": "secret", "evidence": "proof"}
    if has_result:
        check["result"] = "FAIL"
    draft = _draft()
    draft["checks"] = [{"id": "first", "result": "FAIL"}, check]
    pending = tmp_path / "pending.json"
    response = _receive_macos_report(
        MagicMock(), MagicMock(), pending, draft, [], None, deadline=float("inf")
    )
    assert not pending.exists()
    assert "secret" not in str(response)
    assert response["code"] == "check_fields"
    assert response["missing"] == ["checks:1:status"]
    assert "Use checks[1].result instead of status" in macos_worker._check_fields_message(
        response["missing"]
    )
    del check["status"]
    check["result"] = "FAIL"
    assert DRAFT.validate_python(draft)["checks"][1]["result"] == "FAIL"


@pytest.mark.level("integration")
def test_unrelated_invalid_summary_keeps_existing_feedback(tmp_path: Path) -> None:
    draft = _draft()
    draft["summary"] = ["secret"]
    response = _receive_macos_report(
        MagicMock(), MagicMock(), tmp_path / "pending", draft, [], None, deadline=float("inf")
    )
    assert response["code"] == "invalid_assessment"
    assert not (tmp_path / "pending").exists()


@pytest.mark.level("unit")
def test_valid_control_and_failing_observation_remain_valid() -> None:
    draft = _draft()
    draft["review_checks"] = [
        {"id": "criterion", "result": "NOT_APPLICABLE", "evidence": "proof", "reason": "reason"}
    ]
    parsed = DRAFT.validate_python(draft)
    assert parsed["outcome"] == "FAIL"
    assert parsed["checks"][0]["result"] == "FAIL"
    assert parsed["review_checks"][0]["result"] == "NOT_APPLICABLE"


@pytest.mark.level("unit")
def test_mcp_feedback_describes_all_fields_without_values(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = MagicMock()
    connection.__enter__.return_value = connection
    stream = connection.makefile.return_value.__enter__.return_value
    stream.readline.return_value = (
        json.dumps(
            {
                "ok": False,
                "code": "check_fields",
                "missing": [
                    "checks:0:evidence",
                    "review_checks:0:evidence",
                    "review_checks:0:result",
                ],
            }
        ).encode()
        + b"\n"
    )
    monkeypatch.setattr(socket, "socket", lambda *args: connection)
    with pytest.raises(ValueError) as exc:
        macos_worker._mcp_send("unused", {}, timeout=1)
    message = str(exc.value)
    assert "checks[0].evidence must be a string" in message
    assert "review_checks[0].evidence must be a nonblank string" in message
    assert "review_checks[0].result must be PASS or NOT_APPLICABLE" in message


@pytest.mark.level("integration")
def test_nonzero_indexes_and_bounded_locations(tmp_path: Path) -> None:
    draft = _draft()
    draft["checks"] = [{"id": "good", "evidence": "proof"}] + [
        {"id": "check", "evidence": ["secret"]} for _ in range(25)
    ]
    response = _receive_macos_report(
        MagicMock(), MagicMock(), tmp_path / "pending", draft, [], None, deadline=float("inf")
    )
    fields = response["missing"]
    assert isinstance(fields, list)
    assert len(fields) == 20
    assert "checks:1:evidence" in fields
    assert "secret" not in str(response)
    assert not (tmp_path / "pending").exists()


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    "fields",
    [
        ["review_checks:2:evidence", "secret"],
        ["checks:1:result"],
        ["review_checks:1:status"],
        ["checks:10000:status"],
        ["checks:1:status.secret"],
        ["review_checks:01:result"],
        [["secret"]],
        ["checks:0:evidence"] * 21,
    ],
)
def test_untrusted_field_metadata_is_not_reflected(fields: object) -> None:
    assert macos_worker._check_fields_message(fields) == (
        "Correct the assigned report fields. Resubmit on this assignment."
    )


@pytest.mark.level("unit")
def test_nonzero_field_metadata_is_described() -> None:
    message = macos_worker._check_fields_message(["checks:12:evidence", "review_checks:3:result"])
    assert "checks[12].evidence must be a string" in message
    assert "review_checks[3].result must be PASS or NOT_APPLICABLE" in message
