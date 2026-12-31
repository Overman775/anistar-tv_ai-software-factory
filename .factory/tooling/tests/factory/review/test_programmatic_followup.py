"""Verify exact Review command completions through the physical checker and journal."""

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from devtools.subject import CHECKOUT, Subject, prepared_subject
from factory.review import command_execution
from factory.review.check_receipts import receipt_errors
from factory.runtime.commands.boundary import run_project_process
from tests.factory.review.fixture_protocol import ProtocolFixture
from tests.infrastructure.python_runtime.test_filtered_receipt import (
    FILE,
    RIGHT,
    TEST_SOURCE,
    WRONG,
    registered,
)


@pytest.fixture(scope="module")
def checkout(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    reports = tmp_path_factory.mktemp("review-filtered-checker")
    with prepared_subject(Subject(CHECKOUT, explicit=True), reports) as (subject, _):
        (subject.checkout / "pytest.ini").write_bytes((CHECKOUT / "pytest.ini").read_bytes())
        yield subject.checkout


@pytest.mark.level("integration")
@pytest.mark.parametrize(
    ("expected", "fault", "outcome"),
    [
        (2, "", "FAIL"),
        (1, "", "PASS"),
        (2, "wrong-node", "BLOCKED"),
        (2, "no-marker", "BLOCKED"),
        (2, "no-report", "BLOCKED"),
    ],
)
def test_registered_exact_review_stage_and_replay(
    checkout: Path,
    tmp_path: Path,
    expected: int,
    fault: str,
    outcome: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = checkout / FILE
    source = (
        TEST_SOURCE.replace("assert 1 == 1", "assert 1 == 2")
        if fault == "wrong-node"
        else TEST_SOURCE
    )
    probe.write_text(f"EXPECTED = {expected}\n" + source)
    fixture = ProtocolFixture(tmp_path, provision_ocr=False)
    check = registered(tmp_path)
    key = check["id"]
    manifest = {
        **fixture.manifest,
        "candidate_checkout": str(checkout),
        "scope_files": [],
        "source_sha256": {},
        "checks": [],
        "followup_checks": [check],
        "followup_test": {key: RIGHT},
    }
    request = f"programmatic-{expected}-{fault}"

    def launch(execution, cwd, output, started, **kwargs):  # type: ignore[no-untyped-def]
        if fault == "wrong-node":
            argv = [
                f"TARGET={WRONG}" if arg.startswith("TARGET=") else arg for arg in execution["argv"]
            ]
            execution = {**execution, "argv": argv}
        result = run_project_process(execution, cwd, output, started, **kwargs)
        if fault == "no-marker":
            output.write_bytes(
                b"\n".join(
                    line
                    for line in output.read_bytes().splitlines()
                    if not line.startswith(b"FACTORY_TEST_SELECTION ")
                )
            )
        if fault == "no-report":
            (kwargs["writable"][0] / "result.json").unlink(missing_ok=True)
        return result

    try:
        with patch.object(command_execution, "run_project_process", side_effect=launch) as physical:
            with command_execution.project_checks(checkout, manifest, key, request) as marker:
                receipt = command_execution.run_check(
                    checkout, manifest, key, request, marker=marker
                )
            assert command_execution.reconcile(checkout, manifest, key, request) == receipt
            assert physical.call_count == 1
        assert receipt["status"] == outcome, receipt["stages"]
        assert not receipt_errors(manifest, receipt)
        if outcome == "PASS":
            monkeypatch.setenv("TERM_SESSION_ID", "new-review-terminal")
            assert (
                command_execution.validate_current_receipt(
                    checkout, manifest, key, request, None, receipt
                )
                == receipt
            )
            monkeypatch.setenv("TZ", "Etc/GMT+11")
            with pytest.raises(ValueError, match="different inputs"):
                command_execution.validate_current_receipt(
                    checkout, manifest, key, request, None, receipt
                )
        if outcome in {"FAIL", "PASS"}:
            assert receipt["stages"][0]["selection"]["tests"] == [RIGHT + "[1]"]
        if outcome == "BLOCKED":
            tampered = {**receipt, "status": "FAIL"}
            tampered["stages"] = [{**receipt["stages"][0], "status": "FAIL"}]
            assert receipt_errors(manifest, tampered)
    finally:
        probe.unlink()
