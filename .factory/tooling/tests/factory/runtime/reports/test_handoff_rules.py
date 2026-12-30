from __future__ import annotations

import pytest

from factory.project.contracts import ProjectData
from factory.runtime.contracts import WriteProof
from factory.runtime.reports.write_handoff import compare_proofs

CODE = "lib/example.dart"
TEST = "test_label.py"
DOC = "contract.md"
BASELINE = {CODE: "old code", DOC: "old document"}
PROJECT: ProjectData = {"id": "example", "public_contracts": {CODE: [DOC]}}


def _compare(proofs: list[WriteProof], observed: dict[str, str]) -> dict[str, str]:
    return compare_proofs(
        proofs, BASELINE, PROJECT, lambda paths: {path: observed[path] for path in paths}
    )


@pytest.mark.level("unit")
class TestHandoffRules:
    def test_assigned_check_needs_no_file_and_documentation_needs_a_reason(self) -> None:
        proof: WriteProof = {
            "offer": {"code": [CODE], "tests": ["behavior"]},
            "files": {CODE: "old code"},
            "basis": {},
        }
        observed = {CODE: "old code"}

        assert _compare([proof], observed) == {"docs": "documentation or applicability reason"}

        rationale: WriteProof = {
            "offer": {"docs_current": "The public contract did not change"},
            "files": {},
            "basis": {CODE: "old code"},
        }
        assert _compare([proof, rationale], observed) == {}

    def test_outdated_code_and_deleted_regression_file(self) -> None:
        implementation = "labels.py"
        proof: WriteProof = {
            "offer": {
                "code": [implementation],
                "tests": [TEST],
                "docs_current": "No related public contracts",
            },
            "files": {implementation: "old code", TEST: "regression file"},
            "basis": {},
        }
        observed = {implementation: "old code", TEST: "regression file"}
        assert _compare([proof], observed) == {}

        assert _compare([proof], {**observed, implementation: "new code"}) == {
            "code": "current code evidence"
        }
        assert _compare([proof], {**observed, TEST: "DELETED"}) == {
            "tests": "current regression file or assigned check ID"
        }

    def test_changed_contract_requires_updated_current_documentation(self) -> None:
        code: WriteProof = {
            "offer": {"code": [CODE], "tests": ["behavior"]},
            "files": {CODE: "new code"},
            "basis": {},
        }
        rationale: WriteProof = {
            "offer": {"docs_current": "No document changes needed"},
            "files": {},
            "basis": {CODE: "new code"},
        }
        unchanged: WriteProof = {
            "offer": {"docs": [DOC]},
            "files": {DOC: "old document"},
            "basis": {CODE: "new code"},
        }
        updated: WriteProof = {
            "offer": {"docs": [DOC]},
            "files": {DOC: "new document"},
            "basis": {CODE: "new code"},
        }
        observed = {CODE: "new code", DOC: "new document"}
        gap = {"docs": "updated documentation for the current public contract"}

        assert _compare([code, rationale], observed) == gap
        assert _compare([code, unchanged], {**observed, DOC: "old document"}) == gap
        assert _compare([code, updated], {**observed, DOC: "later document"}) == gap
        assert _compare([code, updated], observed) == {}

    def test_supplements_replace_stale_code_tests_and_documentation(self) -> None:
        initial: WriteProof = {
            "offer": {"code": [CODE], "tests": [TEST], "docs": [DOC]},
            "files": {CODE: "old code", TEST: "old regression", DOC: "old document"},
            "basis": {CODE: "old code"},
        }
        patch: WriteProof = {
            "offer": {"code": [CODE], "tests": [TEST]},
            "files": {CODE: "new code", TEST: "new regression"},
            "basis": {},
        }
        docs: WriteProof = {
            "offer": {"docs": [DOC]},
            "files": {DOC: "new document"},
            "basis": {CODE: "new code"},
        }
        observed = {CODE: "new code", TEST: "new regression", DOC: "new document"}

        assert _compare([initial], observed) == {
            "code": "current code evidence",
            "tests": "current regression file or assigned check ID",
            "docs": "updated documentation for the current public contract",
        }
        assert _compare([initial, patch], observed) == {
            "docs": "updated documentation for the current public contract",
        }
        assert _compare([initial, patch, docs], observed) == {}

    def test_snapshot_failure_preserves_path_order(self) -> None:
        proof: WriteProof = {
            "offer": {
                "code": [CODE, "alpha.py"],
                "tests": ["behavior", TEST],
                "docs": [DOC],
            },
            "files": {
                CODE: "old code",
                "alpha.py": "other code",
                TEST: "regression file",
                DOC: "old document",
            },
            "basis": {CODE: "old code"},
        }
        reads: list[list[str]] = []

        def observe(paths: list[str]) -> dict[str, str]:
            reads.append(paths)
            if paths == [CODE]:
                raise OSError("contract source unreadable")
            return {path: proof["files"][path] for path in paths}

        with pytest.raises(OSError, match="contract source unreadable"):
            compare_proofs([proof], BASELINE, PROJECT, observe)

        assert reads == [[CODE, "alpha.py"], [TEST], [CODE]]
