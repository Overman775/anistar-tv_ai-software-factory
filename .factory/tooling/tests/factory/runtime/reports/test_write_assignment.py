"""Compare a generic role assignment with a material-check subgraph on the same checkout shape."""

import json
import sqlite3
import subprocess
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from factory.database.sqlite import workflow_db
from factory.isolated_runs.contracts import Result
from factory.isolated_runs.history import read_closed_journal
from factory.project.profile_io import load_profile
from factory.runtime import graph_inputs
from factory.runtime.state_io import parse_report_draft
from factory.runtime.workflow_core import Invalid, digest, graph_identity
from tests import CLI
from tests.factory.cli_invocation import invoke_cli
from tests.factory.runtime import test_retro_transitions
from tests.factory.runtime.workflow_fixture import WorkflowFixture


class WriteAssignmentTests(unittest.TestCase):
    @pytest.mark.level("integration")
    def test_failed_author_requires_evidence_before_submission_or_finish(self) -> None:
        for stage_result in ("FAIL_CODE", "FAIL_TEST"):
            for ingress in ("prepare", "submit", "finish"):
                with self.subTest(stage_result=stage_result, ingress=ingress):
                    f, _, _, ticket = self.prepare(specialized=False)
                    report = f.report(
                        "write-label", "FAIL", stage_result=stage_result, evidence="  "
                    )
                    before = f.ledger.read()
                    with self.assertRaisesRegex(Invalid, "unsuccessful_attempt.*attempted_work"):
                        if ingress != "finish":
                            draft = dict(report)
                            del draft["files"]
                            f.ledger.prepare_report(
                                "write-label", draft, [], submit=ingress == "submit"
                            )
                        else:
                            f.ledger.finish("write-label", report)
                    after = f.ledger.read()
                    self.assertEqual(before["nodes"]["write-label"], after["nodes"]["write-label"])
                    self.assertEqual(before["counters"], after["counters"])
                    report["unsuccessful_attempt"] = {
                        "attempted_work": "Inspected the implementation",
                        "unmet_requirement": "Preserve whitespace",
                        "evidence": "The operation joins split tokens",
                    }
                    if ingress != "finish":
                        draft = dict(report)
                        del draft["files"]
                        report = dict(
                            f.ledger.prepare_report(
                                "write-label", draft, [], submit=ingress == "submit"
                            )
                        )
                    f.ledger.finish("write-label", report)
                    result = f.ledger.read()["nodes"]["write-label"]
                    self.assertEqual(ticket, result["dispatch_id"])
                    self.assertEqual("blocked", result["status"])
                    self.assertEqual(stage_result, result["report"]["stage_result"])

    @pytest.mark.level("integration")
    def test_failed_author_accepts_direct_evidence(self) -> None:
        for stage_result in ("FAIL_CODE", "FAIL_TEST"):
            with self.subTest(stage_result=stage_result):
                f, _, _, ticket = self.prepare(specialized=False)
                report = f.report(
                    "write-label", "FAIL", stage_result=stage_result, evidence="Observed failure"
                )
                f.ledger.finish("write-label", report)
                result = f.ledger.read()["nodes"]["write-label"]
                self.assertEqual(ticket, result["dispatch_id"])
                self.assertEqual("blocked", result["status"])

    @pytest.mark.level("integration")
    def test_failed_author_rejects_duplicate_generator_results_before_persistence(self) -> None:
        for stage_result in ("FAIL_CODE", "FAIL_TEST"):
            with self.subTest(stage_result=stage_result):
                scenario = test_retro_transitions.RetroTransitionsTests()
                self.addCleanup(scenario.doCleanups)
                scenario.setUp()
                scenario.generator_setup(False, initialize=False)
                f = scenario.f
                node = "write-label"
                generator_input = f.root / "generator-input.txt"
                check = f.g["tasks"]["label"]["required_checks"][-1]
                argv = check["execution"]["argv"]
                argv[-1] = (
                    "from pathlib import Path; "
                    "assert Path('generator-input.txt').read_text() == 'input'; " + argv[-1]
                )
                policy = json.loads(f.fixture_policy)
                policy["gates"][-1]["checks"][0]["execution"]["argv"] = argv
                f.fixture_profile.write_text(json.dumps(policy))
                f.config["_project"] = load_profile(f.fixture_profile)
                f.config["_files"].update(f.config["_project"]["files"])
                f.init()
                f.start(node)

                passed = f.ledger.run_check(node, "generate")
                assert passed["result"] == "PASS"
                duplicate = {**passed, "result": "FAIL", "exit_code": 1, "execution_id": "unknown"}
                report = f.report(
                    node, "FAIL", stage_result=stage_result, checks=[passed, duplicate], evidence=""
                )
                draft = {key: value for key, value in report.items() if key != "files"}
                before = f.ledger.read()
                for submit in (False, True):
                    with self.assertRaisesRegex(Invalid, "Duplicate result check ID"):
                        f.ledger.prepare_report(node, draft, [], submit=submit)
                    self.assertEqual(before, f.ledger.read())
                with self.assertRaisesRegex(Invalid, "Duplicate result check ID"):
                    f.ledger.finish(node, report)
                self.assertEqual(before, f.ledger.read())

                observation = {
                    "id": "observation",
                    "category": "additional",
                    "kind": "observation",
                    "result": "FAIL",
                    "evidence": "The generated text differs from the expected text.",
                }
                with self.assertRaisesRegex(Invalid, "unsuccessful_attempt"):
                    f.ledger.prepare_report(node, {**draft, "checks": [passed, observation]}, [])
                self.assertEqual(before, f.ledger.read())

                generator_input.write_text("invalid")
                failed = f.ledger.run_check(node, "generate", "invalid-input")
                assert failed["result"] == "FAIL"
                draft["checks"] = []
                receipt_ids = [failed["execution_id"]]
                prepared = f.ledger.prepare_report(node, draft, receipt_ids)
                submitted = f.ledger.prepare_report(node, draft, receipt_ids, submit=True)
                self.assertEqual(prepared, submitted)
                self.assertEqual([failed], submitted["checks"])
                f.ledger.finish(node, submitted)
                after = f.ledger.read()
                self.assertEqual(
                    before["nodes"][node]["dispatch_id"], after["nodes"][node]["dispatch_id"]
                )
                self.assertEqual(before["counters"], after["counters"])
                self.assertEqual("blocked", after["nodes"][node]["status"])

    def prepare(self, specialized: bool) -> tuple[WorkflowFixture, Path, str, str]:
        f = WorkflowFixture(self.addCleanup)
        f.require_fixture_review()
        f.fixture_policy += "public_contracts:\n  lib/example.dart: [contract.md]\n"
        config = f.config_file(lambda c: c["execution"].update(workspace="shared"))
        if specialized:
            graphs = config.parent / "graphs"
            parent = graphs / "implement.yaml"
            parent.write_text(
                parent.read_text().replace(
                    "implementer: role-assignment", "implementer: implementer-pilot"
                )
            )
            (graphs / "implementer-pilot.yaml").write_text(
                "id: implementer-pilot\nentry: code\nnodes:\n"
                "  code: {operation: check_code, after: materials}\n"
                "  materials: {call: implementer-materials}\n"
            )
            (graphs / "implementer-materials.yaml").write_text(
                "id: implementer-materials\nentry: tests\nnodes:\n"
                "  tests: {operation: check_tests, after: docs}\n"
                "  docs: {operation: check_docs}\n"
            )
        f.g["tasks"]["label"]["scope"].extend(["contract.md", "test_label.py"])
        author = next(n for n in f.g["nodes"] if n["id"] == "write-label")
        author["owns"] = list(f.g["tasks"]["label"]["scope"])
        (f.root / "contract.md").write_text("label()")
        (f.root / "lib/example.dart").write_text("label()")
        (f.root / "test_label.py").write_text("def test_label(): pass")
        self.f, self.config = f, config
        run_id = self.cmd(
            "init", graph_inputs.propose(f.root, graph_inputs.PROPOSAL.validate_python(f.g))
        )["run_id"]
        self.cmd(
            "claim",
            "write-label",
            "--ticket",
            self.cmd("status")["assignment_tickets"]["write-label"],
        )
        packet = self.cmd("packet", "write-label")
        ticket = packet["dispatch_id"]
        self.cmd(
            "bind",
            "write-label",
            "fixture-author",
            packet["model"]["id"] or "fixture-default",
            "--dispatch",
            ticket,
        )
        return f, config, run_id, ticket

    def cmd(
        self, *args: str, ok: bool = True, in_process: bool = False, fresh_process: bool = False
    ) -> Any:
        argv = [
            "workflow",
            "--workspace",
            str(self.f.root),
            "--config",
            str(self.config),
            *args,
            "--json",
        ]
        if not fresh_process and (in_process or args[0] in {"init", "status", "packet", "bind"}):
            run = invoke_cli(argv, cwd=Path.cwd())
        else:
            run = subprocess.run([*CLI, *argv], capture_output=True, text=True, check=False)
        self.assertEqual(ok, run.returncode == 0, run.stdout + run.stderr)
        body = json.loads(run.stdout)
        return body["result"] if ok else body["error"]

    def report(self, result: dict[str, Any] | None = None) -> str:
        raw = self.f.report("write-label")
        del raw["files"], raw["write_result"]
        if result is not None:
            raw["write_result"] = result
        return graph_inputs.draft_report(self.f.root, parse_report_draft(raw))

    @pytest.mark.level("integration")
    def test_complete_first_delivery_in_both_representations(self) -> None:
        for specialized in (False, True):
            with self.subTest(specialized=specialized):
                f, _, _, ticket = self.prepare(specialized)
                (f.root / "test_label.py").write_text("def test_label(): assert True")
                (f.root / "lib/example.dart").write_text("label(value)")
                (f.root / "contract.md").write_text("label(value)")
                raw = self.report(
                    {
                        "code": ["lib/example.dart"],
                        "tests": ["test_label.py"],
                        "docs": ["contract.md"],
                    }
                )
                submission = self.cmd("prepare-report", "write-label", raw)
                self.assertEqual(ticket, submission["dispatch_id"])
                receipt = submission["report_id"]
                self.cmd("finish", "write-label", receipt)
                author = f.ledger.read()["nodes"]["write-label"]
                self.cmd("finish", "write-label", receipt)
                replayed = f.ledger.read()["nodes"]["write-label"]
                self.assertEqual(receipt, replayed["submission"]["report_id"])
                self.assertEqual(author["report_ref"], replayed["report_ref"])
                self.assertEqual(["verify-label"], list(self.cmd("status")["verification_tickets"]))

    @pytest.mark.level("integration")
    def test_resume_supplement_and_replay_in_both_representations(self) -> None:
        for specialized in (False, True):
            with self.subTest(specialized=specialized):
                f, _, run, ticket = self.prepare(specialized)
                handoff = ["handoff", "write-label", "--dispatch", ticket]
                missing_code = "current code evidence"
                missing_tests = "current regression file or assigned check ID"
                missing_docs = "documentation or applicability reason"
                stale_docs = "updated documentation for the current public contract"
                complete_steps = dict.fromkeys(("code", "tests", "docs"), "current")
                self.assertEqual(
                    {
                        "dispatch_id": ticket,
                        "requests": [],
                        "missing": [missing_code, missing_tests, missing_docs],
                        "steps": (
                            {"code": missing_code, "tests": missing_tests, "docs": missing_docs}
                            if specialized
                            else {}
                        ),
                    },
                    self.cmd(*handoff, in_process=True),
                )
                self.assertIn(
                    "Implementer handoff needs",
                    str(self.cmd("prepare-report", "write-label", self.report(), ok=False)),
                )
                args = [
                    "--request",
                    "local",
                    "--code",
                    "lib/example.dart",
                    "--test",
                    "behavior",
                    "--docs-current",
                    "Local label uses existing contract",
                ]
                first = self.cmd(*handoff, *args)
                self.assertEqual(first, self.cmd(*handoff, *args))
                self.assertEqual(complete_steps if specialized else None, first.get("steps"))
                self.assertEqual(["behavior"], first["proof"]["offer"]["tests"])
                self.assertEqual({"lib/example.dart"}, set(first["proof"]["files"]))
                conflict = self.cmd(
                    *handoff, "--request", "local", "--code", "lib/example.dart", ok=False
                )
                self.assertIn("Request ID already bound to different evidence", str(conflict))
                wrong = self.cmd("handoff", "write-label", "--dispatch", "wrong", *args, ok=False)
                self.assertIn("Wrong Implementer assignment", str(wrong))
                self.cmd("pause", "Resume the existing ticket")
                (f.root / "lib/example.dart").write_text("label(value)")
                (f.root / "test_label.py").write_text("def test_label(): assert True")
                self.cmd("resume")
                resumed = self.cmd(*handoff)
                self.assertEqual(["local"], resumed["requests"])
                self.assertEqual([missing_code, stale_docs], resumed["missing"])
                self.assertEqual([], list(self.cmd("status")["verification_tickets"]))
                self.cmd(
                    *handoff,
                    "--request",
                    "code",
                    "--code",
                    "lib/example.dart",
                    "--test",
                    "test_label.py",
                )
                self.assertIn(
                    "updated documentation",
                    str(self.cmd("prepare-report", "write-label", self.report(), ok=False)),
                )
                (f.root / "contract.md").write_text("label(value)")
                final = self.cmd(*handoff, "--request", "doc", "--docs", "contract.md")
                self.assertEqual(complete_steps if specialized else None, final.get("steps"))
                self.assertEqual(
                    {
                        "dispatch_id": ticket,
                        "requests": ["local", "code", "doc"],
                        "missing": [],
                        "steps": complete_steps if specialized else {},
                    },
                    self.cmd(*handoff, in_process=True),
                )
                receipt = self.cmd("prepare-report", "write-label", self.report())["report_id"]
                self.cmd("finish", "write-label", receipt)
                author_ref = f.ledger.read()["nodes"]["write-label"]["report_ref"]
                verification = self.cmd("status")["verification_tickets"]["verify-label"]
                self.assertEqual(
                    "PASS", self.cmd("verify", "verify-label", "--ticket", verification)["outcome"]
                )
                self.cmd("finish", "write-label", receipt)
                self.assertEqual(
                    final, self.cmd(*handoff, "--request", "doc", "--docs", "contract.md")
                )
                refused = self.cmd(*handoff, "--request", "new", "--docs", "contract.md", ok=False)
                self.assertIn("Need an active bound assignment", str(refused))
                state = f.ledger.read()
                self.assertEqual(author_ref, state["nodes"]["write-label"]["report_ref"])
                self.assertNotEqual(
                    state["nodes"]["write-label"]["dispatch_id"],
                    state["nodes"]["verify-label"]["dispatch_id"],
                )
                self.assertEqual(
                    (run, ticket, verification),
                    (
                        state["run_id"],
                        state["nodes"]["write-label"]["dispatch_id"],
                        state["nodes"]["verify-label"]["dispatch_id"],
                    ),
                )
                self.assertEqual(1, state["nodes"]["verify-label"]["attempt"])
                self.assertEqual("fixture-author", state["nodes"]["write-label"]["handle"])

    @pytest.mark.level("integration")
    def test_nested_assignment_is_pinned_in_both_closed_journals(self) -> None:
        f, config, first, first_ticket = self.prepare(specialized=True)
        graphs = config.parent / "graphs"
        top = graphs / "implement.yaml"
        root_text = top.read_text()
        child = graphs / "implementer-materials.yaml"
        old = child.read_text()
        new = "id: implementer-materials\nentry: tests\nnodes:\n  tests: {operation: check_docs}\n"
        source = workflow_db.database_path(f.root)
        schema_query = "SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name"
        with closing(sqlite3.connect(source)) as db:
            schema = db.execute(schema_query).fetchall()
        args = [
            "--code",
            "lib/example.dart",
            "--test",
            "behavior",
            "--docs-current",
            "The fixture preserves the contract",
        ]
        first_handoff = ["handoff", "write-label", "--dispatch", first_ticket]
        receipt = self.cmd(*first_handoff, "--request", "old-materials", *args)
        self.assertEqual({"code", "tests", "docs"}, receipt["steps"].keys())
        self.cmd("pause", "Replace only the nested assignment definition")
        child.write_text(new)
        self.cmd("resume", fresh_process=True)
        self.assertEqual(receipt, self.cmd(*first_handoff, "--request", "old-materials", *args))
        fresh = self.cmd(*first_handoff, "--request", "after-restart", *args, fresh_process=True)
        self.assertEqual(
            (first_ticket, "after-restart"), (fresh["dispatch_id"], fresh["request_id"])
        )
        self.assertEqual(receipt["proof"], fresh["proof"])
        self.assertEqual({"code": "current", "tests": "current", "docs": "current"}, fresh["steps"])
        submission = self.cmd("prepare-report", "write-label", self.report())
        self.cmd("finish", "write-label", submission["report_id"])
        self.cmd("archive", "cancelled", "Original tested route")
        self.cmd("clean")

        proposal = graph_inputs.propose(f.root, graph_inputs.PROPOSAL.validate_python(f.g))
        second = self.cmd("init", proposal, fresh_process=True)["run_id"]
        second_ticket = self.cmd("status")["assignment_tickets"]["write-label"]
        self.assertNotEqual(first_ticket, second_ticket)
        self.cmd("claim", "write-label", "--ticket", second_ticket)
        packet = self.cmd("packet", "write-label")
        self.cmd(
            "bind",
            "write-label",
            "fixture-reopened",
            packet["model"]["id"] or "fixture-default",
            "--dispatch",
            second_ticket,
        )
        updated = self.cmd(
            "handoff",
            "write-label",
            "--dispatch",
            second_ticket,
            "--request",
            "new-materials",
            *args,
        )
        self.assertEqual({"code": "current", "docs": "current"}, updated["steps"])
        submission = self.cmd("prepare-report", "write-label", self.report())
        self.cmd("finish", "write-label", submission["report_id"])
        self.cmd("archive", "cancelled", "Replacement route")
        self.cmd("clean")
        first_result = Result(outcome="cancelled", reason="Original tested route")
        with closing(sqlite3.connect(source)) as db:
            db.execute("BEGIN")
            a, a_proof, a_checks = read_closed_journal(db, first, first_result)
            b, b_proof, b_checks = read_closed_journal(
                db, second, Result(outcome="cancelled", reason="Replacement route")
            )
            self.assertEqual(schema, db.execute(schema_query).fetchall())
        self.assertEqual(root_text, a.state["definitions"]["implement"])
        self.assertEqual(root_text, b.state["definitions"]["implement"])
        self.assertEqual(old, a.state["definitions"]["implementer-materials"])
        self.assertEqual(new, b.state["definitions"]["implementer-materials"])
        self.assertNotEqual(
            graph_identity(a.state["definitions"]), graph_identity(b.state["definitions"])
        )
        self.assertNotEqual(a_proof.seal, b_proof.seal)
        self.assertEqual([first_ticket], [receipt.dispatch_id for receipt in a_checks])
        self.assertEqual([second_ticket], [receipt.dispatch_id for receipt in b_checks])
        for run, ticket in ((first, first_ticket), (second, second_ticket)):
            report = self.cmd(
                "explain", "write-label", "--dispatch", ticket, "--run", run, fresh_process=True
            )
            self.assertEqual(
                (run, ticket, "PASS"),
                (
                    report["report"]["report"]["run_id"],
                    report["dispatch_id"],
                    report["report"]["report"]["outcome"],
                ),
            )

        for statement, values in (
            (
                "DELETE FROM workflow_definitions WHERE run_id=? AND graph_id='implementer-materials'",
                (first,),
            ),
            (
                "UPDATE workflow_definitions SET yaml=?,sha256=? WHERE run_id=? AND graph_id='implementer-materials'",
                (new, digest(new.encode()), first),
            ),
        ):
            with self.subTest(statement=statement), closing(sqlite3.connect(source)) as db:
                db.execute("BEGIN")
                db.execute(statement, values)
                with self.assertRaisesRegex(Invalid, "Closed journal digest mismatch"):
                    read_closed_journal(db, first, first_result)
                db.rollback()
        self.assertEqual(new, child.read_text())
