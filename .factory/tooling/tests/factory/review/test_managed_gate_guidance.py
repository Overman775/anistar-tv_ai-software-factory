"""Managed Review communicates the same gate rules that validate submissions."""

import sys
from contextlib import chdir
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from factory.review import review_run
from factory.review.protocol.contracts import UNIVERSAL_GATES
from factory.review.protocol.lenses import validate_lens
from tests.factory.review.cycle_fixture import ReviewCycleFixture
from tests.factory.review.test_review_cycle import assessment_for, lens_results


@pytest.mark.level("integration")
def test_initial_managed_packet_classifies_assigned_gates(tmp_path: Path) -> None:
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
    requirement = {"id": "AC1", "source_id": "request", "text": "Record the return"}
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
                            "content": requirement["text"],
                            "captured_at": "fixture",
                        }
                    ],
                    "requirements": [requirement],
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
            "gate-guidance",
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
        packet = review_run.managed_review_packet(root, job)
        for lens, assigned in packet["directions"].items():
            assert set(packet["universal_gates"][lens]) == set(assigned) & set(
                UNIVERSAL_GATES[lens]
            )
        assert "CUSTOM" in packet["directions"]["runtime-safety"]
        assert "CUSTOM" not in packet["universal_gates"]["runtime-safety"]
        guidance = packet["submission_instructions"]
        for word in ("universal", "PASS", "FINDING", "NOT_APPLICABLE", "NOT_RUN", "SYS-INTENT"):
            assert word.lower() in guidance.lower()
        answer = lens_results(packet, fixture.deleted_path)
        operation = job.operation("prompt")
        review_run.managed_review_checkpoint(root, job, "prompt", {"operation_key": operation})
        envelope = {
            "action": "review-submit",
            "review_id": review_id,
            "node": job.node,
            "dispatch": job.dispatch,
            "handle": job.handle,
            "submission": "submit",
        }

        def set_gate(reply: dict[str, Any], gate_id: str, status: str, **fields: str) -> None:
            (gate,) = (
                g for report in reply["reports"] for g in report["gates"] if g["gate_id"] == gate_id
            )
            gate.clear()
            gate.update(gate_id=gate_id, status=status, **fields)

        set_gate(answer, "CUSTOM", "NOT_APPLICABLE", reason="No public API is exposed.")
        for gate, status, fields in (
            ("RUN-SECURITY", "NOT_APPLICABLE", {"reason": "Internal only"}),
            ("RUN-SECURITY", "NOT_RUN", {"reason": "Not checked"}),
            ("RUN-SECURITY", "PASS", {}),
            ("CUSTOM", "NOT_APPLICABLE", {}),
        ):
            invalid = deepcopy(answer)
            set_gate(invalid, gate, status, **fields)
            with pytest.raises(ValueError):
                review_run.managed_review_reply(root, job, {**envelope, "value": invalid})
        manifest = deepcopy(review_run.record(review_id).subject["manifest"])
        manifest["context"]["requirements"] = []
        system = next(
            report for report in answer["reports"] if report["lens"] == "verification-quality"
        )
        diff = {"old": {(fixture.deleted_path, 1)}}
        _, _, errors, _ = validate_lens(system, manifest, diff, {}, packet["directions"])
        assert any("SYS-INTENT must be NOT_RUN" in error for error in errors)
        ungrounded = deepcopy(answer)
        set_gate(ungrounded, "SYS-INTENT", "NOT_RUN", reason="No grounded requirements")
        system = next(
            report for report in ungrounded["reports"] if report["lens"] == "verification-quality"
        )
        _, _, errors, _ = validate_lens(system, manifest, diff, {}, packet["directions"])
        assert any("SYS-INTENT NOT_RUN" in error for error in errors)
        assert not any("SYS-INTENT must be NOT_RUN" in error for error in errors)
        review_run.managed_review_reply(root, job, {**envelope, "value": answer})
