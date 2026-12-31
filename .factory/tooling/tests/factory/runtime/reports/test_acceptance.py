"""Acceptance regressions through the real ledger, with real fixture command execution."""

from __future__ import annotations

import unittest
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from factory.project.contracts import ProjectData
from factory.project.profile_rules import required_checks
from factory.runtime.reports.acceptance import plan_criteria
from factory.runtime.workflow_core import Invalid
from factory.runtime.workflow_graph import validate_graph
from factory.runtime.workflow_sources import lock_source
from tests.factory.runtime import workflow_fixture

_TOOLS = Path(__file__).resolve().parents[4] / "bin"


class AcceptanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = workflow_fixture.WorkflowFixture(self.addCleanup)

    def verifying(self) -> workflow_fixture.WorkflowFixture:
        f = self.fixture
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        return f

    def judging(self) -> tuple[workflow_fixture.WorkflowFixture, dict[str, Any]]:
        f = self.fixture
        (behavior,) = f.g["tasks"]["label"]["required_checks"]
        f.g["tasks"]["label"]["required_checks"].append(
            {
                "id": "view",
                "kind": "observation",
                "category": "acceptance",
                "method": "Inspect the displayed label",
                "assessor": "judge",
                "criteria": list(behavior["criteria"]),
            }
        )
        f.require_fixture_review()
        self.verifying()
        self.assertEqual("PASS", f.verify()["outcome"])
        f.start("review-label")
        return f, f.report("review-label", verdict="APPROVE")

    def register_static_gate(self, check_id: str, scope_path: str) -> ProjectData:
        f = self.fixture
        (behavior,) = f.verification_commands
        f.register_checks(
            behavior,
            {
                "id": check_id,
                "kind": "static",
                "method": "Project static gate",
                "level": "slice",
                "for": {"paths_any": [scope_path]},
                "execution": deepcopy(behavior["execution"]),
            },
        )
        return f.config["_project"]["data"]

    @pytest.mark.level("integration")
    def test_unassigned_criterion_blocks_graph(self) -> None:
        f = self.fixture
        c = deepcopy(f.g["sources"]["request"]["acceptance"][0])
        c["id"] = "AC-02"
        f.g["sources"]["request"]["acceptance"].append(c)
        with self.assertRaisesRegex(Invalid, "Unassigned"):
            f.init()

    @pytest.mark.level("integration")
    def test_canonical_plan_criteria_are_verified_against_actual_source(self) -> None:
        from tests.factory.planning import fixture_plan as module

        plan = module.PLAN.replace("status: draft", "status: approved").replace(
            "approved_revision: none", "approved_revision: 1"
        )
        f = self.fixture
        (f.root / "plan.md").write_text(plan)
        src: dict[str, Any] = dict(
            path="plan.md",
            kind="approved_plan",
            selected_scope="all",
            acceptance=plan_criteria(plan),
        )
        locked = lock_source(f.root, src)
        self.assertEqual("AC-01", locked["acceptance"][0]["id"])
        src["acceptance"][0]["requirement"] = "Weaker invented behavior"
        with self.assertRaisesRegex(Invalid, "differs from approved plan"):
            lock_source(f.root, src)

    @pytest.mark.level("integration")
    def test_approval_validates_the_captured_plan_even_if_the_disk_copy_is_valid(self) -> None:
        from factory import file_reader
        from tests.factory.planning.fixture_plan import PLAN

        plan = PLAN.replace("status: draft", "status: approved").replace(
            "approved_revision: none", "approved_revision: 1"
        )
        root = self.fixture.root
        path = root / "plan.md"
        path.write_text(plan)
        source = dict(
            path="plan.md",
            kind="approved_plan",
            selected_scope="all",
            acceptance=plan_criteria(plan),
        )

        class Snapshot(file_reader.LocalFileReader):
            def read_bytes(self, target: Path) -> bytes:
                if target == path:
                    return plan.replace("## How it works", "## Incomplete").encode()
                return super().read_bytes(target)

        with (
            file_reader.use_reader(Snapshot()),
            self.assertRaisesRegex(Invalid, "BLOCKED_NO_APPROVED_PLAN"),
        ):
            lock_source(root, source)

    @pytest.mark.level("integration")
    def test_cli_imports_decomposition_and_rejects_lost_source_edges(self) -> None:
        import json
        import subprocess

        from factory.database.provider import current_database
        from factory.processes.engine import start
        from factory.processes.publication import identity
        from factory.runtime import graph_inputs
        from factory.runtime.workflow_core import digest
        from tests import CLI
        from tests.factory.cli_invocation import invoke_cli
        from tests.factory.decompose.fixture_task_graph import TaskGraphFixture
        from tests.factory.planning.fixture_plan import PLAN

        f = self.fixture
        f.batch()
        config = f.config_file(lambda _: None)
        plan = PLAN.replace("status: draft", "status: approved").replace(
            "approved_revision: none", "approved_revision: 1"
        )
        # Preserve the exact approved bytes across proposal, locking and publication.
        plan = plan.replace("\n", "\r\n")
        (f.root / "plan.md").write_bytes(plan.encode())
        tasks = {}
        published = f.root / "checked-tasks"
        published.mkdir()
        for key, dependencies in (("label", []), ("second", ["label"])):
            path = f"checked-tasks/{key}.md"
            task = TaskGraphFixture.task(
                key, filename=path, acceptance_ids=["AC-01"], depends_on=dependencies
            )
            blockers = (
                ["API access, including `sandbox`", "Approved artwork"] if key == "label" else []
            )
            task["blocked_by"] = blockers
            (f.root / path).write_text(
                f"# {key}\n- **ID:** {key}\n- **Blocked by:** {', '.join(blockers) or '—'}\n- **Depends on:** {', '.join(dependencies) or '—'}\n- **Acceptance criteria:** AC-01\n"
            )
            raw = (f.root / path).read_bytes()
            tasks[key] = {
                "path": path,
                "snapshot": raw.decode(),
                "content_hash": digest(raw),
                "blocked_by": blockers,
                "depends_on": dependencies,
                "acceptance_ids": ["AC-01"],
                "contributes_to_acceptance_ids": [],
                "local_acceptance_criteria": [],
                "outcome": task["outcome"],
            }
        # The decomposition process suite separately produces this publication through both review paths.
        run = start(
            f.root,
            "decompose",
            "verified-steps",
            {"source_lock": {"plan_content_hash": "sha256:" + digest(plan.encode())}},
            config.parent / "graphs",
        )
        run.state.terminal = "completed"
        run.state.phase = "published"
        run.state.facts = {
            "publication": {"destination": "checked-tasks", "owned": identity(published)},
            "gate": {"tasks": tasks},
        }
        current_database().processes.save(
            f.root, run, "publish", "verified-test-input", "publish", {}
        )
        f.g["tasks"]["second"]["depends_on"] = []
        next(n for n in f.g["nodes"] if n["id"] == "write-second")["depends_on"] = []
        plan_only = graph_inputs.propose_plan(f.root, f.g, "request", "plan.md")
        bounded = graph_inputs.propose_plan(
            f.root,
            f.g,
            "request",
            "plan.md",
            scope="label only",
            selected_acceptance_ids=["AC-01"],
            directive="Use the approved label",
        )
        scoped = graph_inputs.PROPOSAL.validate_python(
            f.ledger.runs.read_input(f.root, "plan", bounded)
        )
        self.assertEqual(scoped["sources"]["request"]["selected_acceptance_ids"], ["AC-01"])
        self.assertEqual(scoped["sources"]["request"]["directive"], "Use the approved label")
        command = [*CLI, "workflow", "--workspace", str(f.root), "--config", str(config)]
        for candidate in (plan_only, bounded):
            subprocess.run([*command, "validate", candidate], capture_output=True, check=True)
        proposal = graph_inputs.propose_plan(
            f.root, f.g, "request", "plan.md", decomposition_run=run.run_id
        )
        typed = graph_inputs.PROPOSAL.validate_python(
            f.ledger.runs.read_input(f.root, "plan", proposal)
        )
        self.assertEqual(["label"], typed["tasks"]["second"]["depends_on"])
        self.assertEqual(
            "checked-tasks/label.md", typed["sources"]["request"]["upstream_tasks"]["label"]["path"]
        )
        broken = deepcopy(typed)
        broken["tasks"]["second"]["depends_on"] = []
        lost = graph_inputs.propose(f.root, broken)
        rejected = subprocess.run(
            [*command, "init", lost], capture_output=True, text=True, check=False
        )
        self.assertNotEqual(0, rejected.returncode)
        self.assertIn("Lost hard dependency", rejected.stderr)
        subprocess.run([*command, "init", proposal], capture_output=True, check=True)
        state = f.ledger.read()
        self.assertEqual(
            "payment-webview-trusted-ca", state["graph"]["sources"]["request"]["plan_id"]
        )
        self.assertEqual(["label"], state["graph"]["tasks"]["second"]["depends_on"])
        self.assertNotIn("write-second", f.ledger.next_actions()["runnable"])

        def status() -> dict[str, Any]:
            run = invoke_cli([*command[len(CLI) :], "status"], cwd=Path.cwd())
            self.assertEqual(run.returncode, 0, (run.stdout, run.stderr))
            self.assertEqual(run.stderr, "")
            result = json.loads(run.stdout)["result"]
            assert isinstance(result, dict)
            return result

        def resolve(token: str, evidence: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [*command, "resume-task", "label", evidence, "--stop", token],
                capture_output=True,
                text=True,
                check=False,
            )

        waiting = status()
        self.assertNotIn("write-label", waiting["assignment_tickets"])
        denied = subprocess.run(
            [*command, "claim", "write-label", "--ticket", "unissued"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("External prerequisite", denied.stderr)
        self.assertEqual(f.ledger.read()["nodes"]["write-label"]["attempt"], 0)
        stops = {name: token for token, name in waiting["source_stops"]["label"].items()}
        self.assertEqual(set(stops), {"API access, including `sandbox`", "Approved artwork"})
        self.assertNotEqual(0, resolve(stops["API access, including `sandbox`"], "").returncode)
        self.assertEqual(
            0,
            resolve(
                stops["API access, including `sandbox`"], "API credential provisioned"
            ).returncode,
        )
        partial = status()
        self.assertNotIn("write-label", partial["runnable"])
        self.assertEqual(list(partial["source_stops"]["label"].values()), ["Approved artwork"])
        self.assertNotEqual(
            0, resolve(stops["API access, including `sandbox`"], "Replayed answer").returncode
        )
        self.assertEqual(
            0, resolve(stops["Approved artwork"], "Owner approved asset v2").returncode
        )
        self.assertEqual(f.ledger.read()["counters"], {})
        self.assertIn("write-label", status()["assignment_tickets"])
        f.claim("write-label")
        f.ledger.prepare_packet("write-label")
        self.assertEqual(set(f.stored_packet("write-label")["source"]["upstream_tasks"]), {"label"})
        self.assertEqual(
            f.stored_packet("write-label")["source_resolutions"],
            {
                "API access, including `sandbox`": "API credential provisioned",
                "Approved artwork": "Owner approved asset v2",
            },
        )
        original = f.ledger.read()["nodes"]["write-label"]["assignment"]["source"]["upstream_tasks"]
        self.assertEqual(set(original), {"label", "second"})

    @pytest.mark.level("integration")
    def test_explicit_partial_scope_retains_unselected_criteria_without_claiming_pass(self) -> None:
        f = self.fixture
        src = f.g["sources"]["request"]
        c = deepcopy(src["acceptance"][0])
        c["id"] = "AC-02"
        src["acceptance"].append(c)
        src.update(selected_scope="label only", selected_acceptance_ids=["AC-01"])
        f.init()
        f.complete()
        self.assertEqual(2, len(f.ledger.read()["graph"]["sources"]["request"]["acceptance"]))

    @pytest.mark.level("integration")
    def test_integration_rechecks_other_sources_without_colliding_ac_ids(self) -> None:
        f = self.fixture
        f.batch()
        f.g["sources"]["other"] = deepcopy(f.g["sources"]["request"])
        f.g["tasks"]["second"]["source"] = "other"
        with self.assertRaisesRegex(Invalid, "Integration must recheck"):
            validate_graph(f.g, f.config)
        task = f.g["tasks"]["integrated"]
        task["acceptance_ids"].append("other:AC-01")
        task["required_checks"][0]["criteria"].append("other:AC-01")
        validate_graph(f.g, f.config)

    @pytest.mark.level("integration")
    def test_decomposed_task_acceptance_is_a_single_header_field(self) -> None:
        f = self.fixture
        source = dict(
            path="task.md",
            kind="factory_decompose_task",
            acceptance=f.g["sources"]["request"]["acceptance"],
        )
        line = "- **Acceptance criteria:** AC-01\n"
        path = f.root / "task.md"
        path.write_text(line + "\n## Notes\n" + line)
        self.assertEqual(path.read_text(), lock_source(f.root, source)["snapshot"])
        for value in (
            "## Notes\n" + line,
            line + line,
            line.replace("AC-01", "XAC-01"),
            line.replace("AC-01", "AC-01Z"),
        ):
            path.write_text(value)
            with self.subTest(value=value), self.assertRaises(Invalid):
                lock_source(f.root, source)

    @pytest.mark.level("integration")
    def test_preparatory_task_keeps_local_and_parent_acceptance_distinct(self) -> None:
        f = self.fixture
        (f.root / "task.md").write_text(
            "- **Acceptance criteria:** —\nLocal goal: prepare the fixture.\n"
        )
        source = dict(
            path="task.md",
            kind="factory_decompose_task",
            acceptance=f.g["sources"]["request"]["acceptance"],
        )
        with self.assertRaisesRegex(Invalid, "local acceptance"):
            lock_source(f.root, source)
        source.update(acceptance_origin="task_local", parent_plan_ref="plan/CAP-01")
        self.assertEqual("task_local", lock_source(f.root, source)["acceptance_origin"])

    @pytest.mark.level("integration")
    def test_functional_contributor_accepts_local_goal_before_parent_closer(self) -> None:
        f = self.fixture
        f.batch()
        task = f.g["tasks"]["label"]
        task.update(
            acceptance_ids=[],
            contributes_to_acceptance_ids=["AC-01"],
            parent_plan_ref="plan/CAP-01",
            local_acceptance_criteria=[
                dict(
                    id="AC-01",
                    applies_to="global",
                    requirement="Producer emits the local contract",
                    verification="Producer contract fixture",
                )
            ],
        )
        task["required_checks"][0]["criteria"] = ["local:AC-01"]
        f.init()
        f.complete()
        f.start("write-second")
        f.ledger.finish("write-second", f.report("write-second"))
        self.assertEqual("PASS", f.verify("verify-second")["outcome"])
        f.ledger.accept("accept-second")
        self.assertEqual("PASS", f.verify("verify-all")["outcome"])
        f.start("review-all", "integration-judge")
        f.ledger.finish("review-all", f.report("review-all", verdict="APPROVE", findings=[]))
        f.ledger.accept("accept-all")
        f.ledger.archive("completed", "Local contributor then parent closer")
        state = f.ledger.read()
        self.assertEqual([], state["graph"]["tasks"]["label"]["acceptance_ids"])
        for node, expected in (("verify-label", ["local:AC-01"]), ("verify-all", ["AC-01"])):
            receipt = state["nodes"][node]["engine_verification"]["receipts"]["behavior"]
            self.assertEqual(expected, state["executions"][receipt]["result"]["criteria"])

    @pytest.mark.level("integration")
    def test_local_and_parent_check_ids_do_not_alias(self) -> None:
        f = self.fixture
        task = f.g["tasks"]["label"]
        task["local_acceptance_criteria"] = [
            dict(
                id="AC-01",
                applies_to="global",
                requirement="Local contract",
                verification="Fixture",
            )
        ]
        with self.assertRaisesRegex(Invalid, "no required check"):
            f.init()
        task["required_checks"][0]["criteria"].append("local:AC-01")
        f.init()
        f.complete()

    @pytest.mark.level("integration")
    def test_criterion_without_check_blocks_graph(self) -> None:
        f = self.fixture
        f.g["tasks"]["label"]["required_checks"][0].update(category="project", criteria=[])
        with self.assertRaisesRegex(Invalid, "no required check"):
            f.init()

    @pytest.mark.level("integration")
    def test_additional_observation_cannot_replace_required_judge_assessment(self) -> None:
        f, report = self.judging()
        extra = dict(
            id="edge",
            category="additional",
            kind="observation",
            result="PASS",
            evidence="Observed an additional edge",
        )
        before = f.ledger.read()
        with self.assertRaisesRegex(Invalid, "Missing required check results: view"):
            f.ledger.finish("review-label", {**report, "checks": [extra]})
        self.assertEqual(f.ledger.read(), before)
        check = f.g["tasks"]["label"]["required_checks"][-1]
        report["checks"] = [{**check, "result": "PASS", "evidence": "Verified the label"}, extra]
        f.ledger.finish("review-label", report)
        f.ledger.accept("accept-label")
        self.assertEqual(f.ledger.read()["revision"], before["revision"])

    @pytest.mark.level("integration")
    def test_additional_failure_requires_resolution(self) -> None:
        f, report = self.judging()
        check = f.g["tasks"]["label"]["required_checks"][-1]
        extra: dict[str, Any] = dict(
            id="edge",
            category="additional",
            kind="observation",
            result="FAIL",
            evidence="Inspected an unrelated probe",
        )
        report["checks"] = [{**check, "result": "PASS", "evidence": "Verified the label"}, extra]
        before = f.ledger.read()
        with self.assertRaisesRegex(
            Invalid, "Failed/incomplete command evidence|explicit resolution"
        ):
            f.ledger.finish("review-label", report)
        self.assertEqual(f.ledger.read(), before)
        extra["resolution"] = {
            "disposition": "invalid_check",
            "reason": "Probe used an unrelated fixture",
        }
        f.ledger.finish("review-label", report)
        f.ledger.accept("accept-label")

    @pytest.mark.level("integration")
    def test_additional_observation_cannot_hide_blocking_finding(self) -> None:
        f, report = self.judging()
        check = f.g["tasks"]["label"]["required_checks"][-1]
        report["checks"] = [{**check, "result": "PASS", "evidence": "Verified the label"}]
        report["findings"] = [
            dict(
                id="REV-01",
                blocking=True,
                status="open",
                owner_role="implementer",
                summary="Regression",
                evidence="Observed behavior violates the acceptance criterion",
            )
        ]
        with self.assertRaisesRegex(Invalid, "Unresolved or omitted blocking review finding"):
            f.ledger.finish("review-label", report)

    @pytest.mark.level("integration")
    def test_required_project_gate_cannot_be_replaced_by_acceptance_tests(self) -> None:
        f = self.fixture
        self.register_static_gate("project-static", "lib/example.dart")
        original = deepcopy(f.g)
        original["tasks"]["label"]["required_checks"] = [
            c for c in original["tasks"]["label"]["required_checks"] if c["id"] != "project-static"
        ]
        with self.assertRaisesRegex(Invalid, "missing/changed mandatory check: project-static"):
            f.ledger.init(original, f.config)
        self.verifying()
        verified = f.verify()
        self.assertEqual("PASS", verified["outcome"])
        self.assertEqual({"behavior", "project-static"}, set(verified["receipts"]))
        f.ledger.accept("accept-label")

    @pytest.mark.level("integration")
    def test_revision_may_add_but_not_remove_required_checks(self) -> None:
        f = self.fixture
        extra = "lib/additional.dart"
        (f.root / extra).write_text("Additional verification input")
        profile = self.register_static_gate("extra-project", extra)
        f.init()
        g = deepcopy(f.ledger.read()["graph"])
        task = g["tasks"]["label"]
        task["scope"].append(extra)
        task["required_checks"].extend(
            c for c in required_checks(profile, task, final=True) if c["id"] == "extra-project"
        )
        f.ledger.revise(g, "Additional applicable gate")
        del task["required_checks"][1]
        with self.assertRaisesRegex(Invalid, "missing/changed mandatory check: extra-project"):
            f.ledger.revise(g, "Drop gate from retained scope")
        task["scope"].remove(extra)
        with self.assertRaisesRegex(Invalid, "weaken required checks"):
            f.ledger.revise(g, "Drop gate and verification scope")

    @pytest.mark.level("integration")
    def test_observation_can_confirm_criterion_without_fake_shell_command(self) -> None:
        f, report = self.judging()
        check = f.g["tasks"]["label"]["required_checks"][-1]
        report["checks"] = [{**check, "result": "PASS", "evidence": "Comparison notes"}]
        f.ledger.finish("review-label", report)
        f.ledger.accept("accept-label")
        accepted = f.ledger.read()
        observed = accepted["nodes"]["review-label"]["report"]["checks"][0]
        self.assertEqual("Comparison notes", observed["evidence"])
        self.assertIsNone(observed.get("command"))
        self.assertIsNone(observed.get("exit_code"))

    @pytest.mark.level("integration")
    def test_required_observation_without_evidence_cannot_finish_judge(self) -> None:
        f, report = self.judging()
        check = f.g["tasks"]["label"]["required_checks"][-1]
        report["checks"] = [{**check, "result": "PASS", "evidence": ""}]
        with self.assertRaisesRegex(Invalid, "Failed/incomplete command evidence|not passed"):
            f.ledger.finish("review-label", report)


if __name__ == "__main__":
    unittest.main()
