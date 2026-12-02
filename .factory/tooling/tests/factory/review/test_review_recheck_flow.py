"""Carry a finding across an unread red candidate and prove its resolution."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from factory.review.protocol.contracts import wire_identity
from tests import CLI
from tests.factory.review.cycle_fixture import RecordedCheck, ReviewCycleFixture
from tests.factory.review.fixture_protocol import source_evidence, write_json
from tests.factory.review.test_review_cycle import assess, lens_results


class ReviewRecheckTests(unittest.TestCase):
    def test_unread_candidate_preserves_the_last_read_and_finding(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            root = folder / "project"
            profile = root / ".factory/project/project.yaml"
            profile.parent.mkdir(parents=True)
            profile.write_text("id: local-recheck\n", encoding="utf-8")
            (root / "AGENTS.md").write_text("Fixture policy.\n", encoding="utf-8")
            fixture = ReviewCycleFixture(
                root, baseline_paths=[profile.relative_to(root).as_posix(), "AGENTS.md"]
            )
            change = root / fixture.edited_path
            history = root / fixture.added_path
            check = RecordedCheck(folder / "commands")
            request = folder / "request.json"
            output = folder / "output.json"
            reference = folder / "previous.json"
            write_json(
                request,
                {
                    "mode": "local",
                    "target": "Record one return history entry",
                    "base_sha": fixture.base_sha,
                    "scope_files": fixture.scope,
                    "context": {
                        "sources": [
                            {
                                "id": "accepted-task",
                                "locator": "fixture:order",
                                "content": "Record a single history entry for each return.",
                                "captured_at": "fixture",
                            }
                        ],
                        "requirements": [
                            {
                                "id": "AC1",
                                "source_id": "accepted-task",
                                "text": "One return triggers one entry.",
                            }
                        ],
                        "limitations": [],
                        "pr": None,
                    },
                    "command_selection_reason": "The fixture checks each current candidate.",
                    "additional_checks": [
                        {
                            "id": "full",
                            "method": "recorded fixture check",
                            "execution": {"argv": check.argv("full")},
                        }
                    ],
                },
            )

            def native(run: str, name: str, *args: str) -> dict[str, Any]:
                completed = subprocess.run(
                    [*CLI, "review", "run", name, "--run", run, *args, "--json"],
                    cwd=root,
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout)
                return dict(json.loads(completed.stdout))

            def begin(run: str, previous: dict[str, Any] | None = None) -> dict[str, Any]:
                options: tuple[str, ...] = ()
                if previous is not None:
                    write_json(reference, previous)
                    options = ("--previous-report", str(reference))
                native(run, "init", "--input", str(request), *options)
                native(run, "check", "--id", "full", "--request", "current-full")
                return dict(native(run, "history")["subject"]["manifest"])

            def read(run: str, finding: bool) -> dict[str, Any]:
                assess(lambda *args: native(run, *args), output)
                assignment = native(run, "assignment", "--id", "reviewer-main")
                worker = (
                    "--id",
                    "reviewer-main",
                    "--dispatch",
                    assignment["dispatch"],
                    "--handle",
                    "main",
                )
                native(run, "bind", *worker)
                packet = native(run, "packet", *worker)
                result = lens_results(packet, fixture.deleted_path)
                if finding:
                    direction = result["reports"][1]
                    gate = direction["gates"][0]
                    gate["status"] = "FINDING"
                    direction["findings"] = [
                        {
                            "finding_id": "F-RETURN",
                            "gate_id": gate["gate_id"],
                            "path": fixture.edited_path,
                            "line": 1,
                            "rule": "One return records one event",
                            "description": "A return currently creates two entries.",
                            "fix": "Create one entry only.",
                            "severity": "high",
                            "confidence": "low",
                            "evidence": [source_evidence(fixture.edited_path)],
                        }
                    ]
                    gate["evidence"] = [source_evidence(fixture.edited_path)]
                write_json(output, result)
                submitted = native(run, "submit", *worker, "--input", str(output))
                self.assertEqual(submitted["errors"], [])
                return packet

            def finish(
                run: str, manifest: dict[str, Any], key: str, **value: Any
            ) -> dict[str, Any]:
                write_json(output, {**wire_identity(manifest), **value})
                return native(run, "finish", "--input", str(output), "--request", key)

            change.write_text("duplicate return entry\n", encoding="utf-8")
            s1 = begin("original")
            read("original", True)
            original = finish("original", s1, "known-defect", code_verdict="NEEDS_WORK")
            self.assertEqual(original["blocking_finding_ids"], ["F-RETURN"])

            change.write_text("one return entry\n", encoding="utf-8")
            history.write_text("wrong history field\n", encoding="utf-8")
            check.fail_next("full")
            begin("red-intermediate", original["report_ref"])
            red = native("red-intermediate", "report")
            self.assertEqual(red["result"]["pipeline_status"], "INCOMPLETE")
            self.assertEqual(red["result"]["last_read"], original["report_ref"])
            self.assertIn("F-RETURN", red["result"]["open_prior_findings"])

            history.write_text("saved history entry\n", encoding="utf-8")
            s3 = begin("fixed", red["reference"])
            packet = read("fixed", False)
            self.assertEqual(packet["last_read"], original["report_ref"])
            self.assertEqual(packet["previous_review"], red["reference"])
            self.assertIn("F-RETURN", packet["previous_findings"])
            delta = packet["recheck_diff"]["diff"]
            self.assertIn("-duplicate return entry", delta)
            self.assertIn("+one return entry", delta)
            self.assertIn("+saved history entry", delta)
            self.assertNotIn("wrong history field", delta)
            missing = finish("fixed", s3, "unspecified-fix", code_verdict="APPROVE")
            self.assertEqual(missing["pipeline_status"], "INCOMPLETE")
            self.assertIn("F-RETURN", missing["open_prior_findings"])
            accepted = finish(
                "fixed",
                s3,
                "proven-fix",
                code_verdict="APPROVE",
                finding_resolutions=[
                    {
                        "finding_id": "F-RETURN",
                        "status": "resolved",
                        "reason": "Current return writes one entry and retains its history.",
                        "evidence": [source_evidence(fixture.edited_path)],
                    }
                ],
            )
            self.assertEqual(
                (accepted["pipeline_status"], accepted["code_verdict"]), ("COMPLETE", "APPROVE")
            )
            self.assertEqual(accepted["open_prior_findings"], {})
            self.assertEqual(check.runs(), ["full", "full", "full"])


class ProtectedFollowupTests(unittest.TestCase):
    def test_previous_rule_citation_respects_current_instruction_access(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import Mock

        from factory.processes.records import ProcessRun, ProcessState
        from factory.review.prior_findings import prior_reading
        from factory.review.protocol.shapes import ReviewReportRef
        from factory.review.review_run import public_history

        path = "lib/example.dart"
        rule = "docs/archive-guide.md"
        scopes = {
            "scope_files": [path],
            "context": {"requirements": []},
            "target": "Review receipt",
        }
        root = Path.cwd()
        before = SimpleNamespace(
            subject={
                "manifest": scopes,
                "workspace": str(root.resolve()),
                "rules_policy": {"id": "policy"},
            }
        )
        repository = Mock()
        repository.get.return_value = before
        report = {
            "pipeline_status": "COMPLETE",
            "findings": [
                {
                    "finding_id": "R-1",
                    "severity": "high",
                    "path": path,
                    "evidence": [],
                    "rule_reference": {
                        "layer": "worker",
                        "path": path,
                        "source": rule,
                        "quote": "Archived rule sample text",
                    },
                }
            ],
        }
        previous: ReviewReportRef = {
            "review_id": "prior",
            "version": 1,
            "snapshot_id": "a" * 64,
            "sha256": "b" * 64,
        }
        for blocked, project in (
            ([], {"secret_patterns": [rule]}),
            ([{"role": "excluded", "old": None, "new": rule}], {}),
        ):
            with self.subTest(blocked=blocked):
                current = {
                    "manifest": {**scopes, "selection": blocked},
                    "rules_policy": {"id": "policy", "access": {"factory": {}, "project": project}},
                }
                carried = prior_reading(repository, root, previous, report, current)
                self.assertFalse(carried["prior_reference_visible"])
                self.assertIsNone(carried["last_read"])
                self.assertTrue(carried["open_prior_findings"]["R-1"]["withheld"])
                self.assertNotIn("Archived rule sample text", str(carried))
                run = ProcessRun(
                    run_id="current",
                    process="code-review",
                    subject={**current, "previous_review": {"reference": previous, **carried}},
                    definitions={},
                    handlers={},
                    state=ProcessState(phase="intake"),
                    revision=0,
                )
                self.assertNotIn("reference", public_history(run, [])["subject"]["previous_review"])
                self.assertEqual(previous, run.subject["previous_review"]["reference"])

    def test_partly_restricted_review_evidence_keeps_only_an_opaque_obligation(self) -> None:
        from factory.review.prior_findings import restrict_mutations

        def section(path: str, text: str) -> str:
            return (
                f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
                "@@ -1 +1 @@\n-original\n" + f"+{text}\n"
            )

        inert_evidence = {
            "scenario": {"finding_id": "S-1", "paths": ["notes/allowed.md"], "note": "sample note"},
            "patch": {
                "paths": ["notes/allowed.md", "archive/other.md"],
                "diff": section("notes/allowed.md", "ordinary note")
                + section("archive/other.md", "withheld evidence marker"),
            },
        }
        common: dict[str, Any] = {"selection": []}
        restricted = {
            "manifest": common,
            "rules_policy": {
                "access": {"factory": {}, "project": {"secret_patterns": ["archive/**"]}}
            },
        }
        permitted = {"manifest": common, "rules_policy": {"access": {"factory": {}, "project": {}}}}
        self.assertEqual(
            {"R-1": {"withheld": True, "finding_id": "S-1"}},
            restrict_mutations(restricted, {"R-1": inert_evidence}),
        )
        self.assertEqual(
            {"R-1": inert_evidence}, restrict_mutations(permitted, {"R-1": inert_evidence})
        )

    def test_public_implement_binding_omits_unproven_or_restricted_prior_reference(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch

        from factory.review.protocol.shapes import ReviewReportRef
        from factory.runtime.contracts import ReviewBinding
        from factory.runtime.final_review import public_binding

        reference: ReviewReportRef = {
            "review_id": "archived-review",
            "version": 1,
            "snapshot_id": "a" * 64,
            "sha256": "b" * 64,
        }
        pending: ReviewBinding = {
            "key": "request",
            "snapshot_id": "c" * 64,
            "obligations": "d" * 64,
            "previous_report": reference,
        }
        self.assertNotIn("previous_report", public_binding(Path.cwd(), pending))
        bound: ReviewBinding = {**pending, "review_id": "current-review"}
        for visible in (True, False, None):
            prior: dict[str, Any] = {"reference": reference}
            if visible is not None:
                prior["prior_reference_visible"] = visible
            current = SimpleNamespace(subject={"previous_review": prior})
            with patch("factory.runtime.final_review.current_database") as database:
                database.return_value.processes.get.return_value = current
                self.assertEqual(
                    visible is True, "previous_report" in public_binding(Path.cwd(), bound)
                )
            self.assertIn("previous_report", bound)
