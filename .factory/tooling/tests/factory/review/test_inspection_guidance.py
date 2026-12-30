"""Initial managed Review guidance agrees with inspection evidence validation."""

import sys
from contextlib import chdir
from pathlib import Path

import pytest

from factory.review import review_run
from factory.review.protocol.evidence import validate_evidence
from tests.factory.review.cycle_fixture import ReviewCycleFixture
from tests.factory.review.test_review_cycle import assessment_for


@pytest.mark.level("integration")
def test_initial_main_packet_explains_inspection_evidence(tmp_path: Path) -> None:
    root = tmp_path / "project"
    profile = root / ".factory/project/project.yaml"
    profile.parent.mkdir(parents=True)
    profile.write_text(
        "id: managed-review-fixture\ngates:\n- id: review-criteria\n"
        "  at: [code-review.complete]\n  criteria:\n"
        "  - {id: CUSTOM, lens: runtime-safety, question: 'Is the API preserved?'}\n",
        encoding="utf-8",
    )
    (root / "AGENTS.md").write_text("Fixture policy.\n", encoding="utf-8")
    fixture = ReviewCycleFixture(
        root, baseline_paths=[profile.relative_to(root).as_posix(), "AGENTS.md"]
    )
    parent = "run-" + "a" * 12
    with chdir(root):
        review_id = review_run.initialize_request(
            {
                "mode": "local",
                "target": "Local receipt history",
                "base_sha": fixture.base_sha,
                "scope_files": fixture.scope,
                "context": {
                    "sources": [
                        {
                            "id": "request",
                            "locator": "user:request",
                            "content": "Record the return",
                            "captured_at": "fixture",
                        }
                    ],
                    "requirements": [
                        {"id": "AC1", "source_id": "request", "text": "Record the return"}
                    ],
                    "limitations": [],
                    "pr": None,
                },
                "command_selection_reason": "Registered fixture check",
                "additional_checks": [
                    {
                        "id": "tests",
                        "method": "Verify the fixture",
                        "execution": {"argv": [sys.executable, "-c", "print(1)"]},
                    }
                ],
            },
            "inspection-guidance",
        )["run_id"]
        job = review_run.managed_review_job(root, parent, review_id)
        assert job is not None
        review_run.managed_review_checkpoint(root, job, "bound", {"handle": job.handle})
        packet = review_run.managed_review_packet(root, job)
        operation = job.operation("prompt")
        review_run.managed_review_checkpoint(root, job, "prompt", {"operation_key": operation})
        review_run.managed_review_reply(
            root,
            job,
            {
                "action": "review-submit",
                "review_id": review_id,
                "node": job.node,
                "dispatch": job.dispatch,
                "handle": job.handle,
                "submission": "decision-submit",
                "value": assessment_for(packet),
            },
        )
        review_run.managed_review_checkpoint(
            root, job, "sealed", {"proof_id": "1" * 64, "operation_key": operation}
        )
        job = review_run.managed_review_job(root, parent, review_id)
        assert job is not None and job.node == "reviewer-main"
        review_run.managed_review_checkpoint(root, job, "bound", {"handle": job.handle})
        guidance = review_run.managed_review_packet(root, job)["submission_instructions"]

    assert "without a quote" in guidance
    assert "line within the pinned source_evidence" in guidance
    assert "authorized pinned candidate file outside source_evidence" in guidance
    assert "quote matching the cited line on the specified side" in guidance
    assert "side defaults to new" in guidance


@pytest.mark.level("unit")
def test_inspection_evidence_branches_and_invalid_neighbors() -> None:
    manifest = {"source_evidence": {"pinned.sh": {"content": "first\nsecond\n"}}}

    def read_source(path: str, side: str) -> str:
        if path != "candidate.py":
            raise ValueError("unauthorized")
        return {"new": "new first\nnew second\n", "old": "old first\nold second\n"}[side]

    diff = {"read_source": read_source}
    for item, expected in (
        ({"path": "pinned.sh", "line": 2}, True),
        ({"path": "pinned.sh", "line": 3}, False),
        ({"path": "candidate.py", "line": 2, "quote": "new second"}, True),
        ({"path": "candidate.py", "line": 2, "side": "old", "quote": "old second"}, True),
        ({"path": "candidate.py", "line": 2}, False),
        ({"path": "candidate.py", "line": 2, "quote": "wrong"}, False),
        ({"path": "candidate.py", "line": 3, "quote": "new second"}, False),
        ({"path": "secret.py", "line": 1, "quote": "first"}, False),
    ):
        valid, _ = validate_evidence({"kind": "inspection", **item}, manifest, diff, {})
        assert valid is expected
