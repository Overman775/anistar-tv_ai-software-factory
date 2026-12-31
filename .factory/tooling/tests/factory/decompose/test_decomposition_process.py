"""Recover a separate approved plan and independent worker handoffs by process ID."""

import json
import shutil
import subprocess
import unittest
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from factory.database.provider import current_database
from factory.decompose.assemble import REVIEW_CRITERIA
from factory.decompose.generate_task_graph import write_graph
from factory.decompose.graph.task_data import normalized_plan_hash
from factory.decompose.staging.manifest import staged_manifest
from factory.gates.gate_contract import digest, evidence
from factory.processes import bundle, cli, decompose, engine
from factory.project.profile_io import load_profile
from factory.runtime import graph_inputs
from tests import CLI
from tests.factory.cli_invocation import invoke_cli
from tests.factory.decompose.fixture_task_graph import TaskGraphFixture
from tests.factory.planning.fixture_plan import PLAN
from tests.factory.runtime.workflow_fixture import WorkflowFixture
from tests.fixture_bundle import ROOT


@pytest.mark.level("integration")
class DecompositionProcessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.f = TaskGraphFixture(self.addCleanup)
        self.execution = WorkflowFixture(self.addCleanup)
        self.implement_config = self.execution.config_file(
            lambda c: c["execution"].update(workspace="shared")
        )
        self.root = self.execution.root
        self.f.root = self.root
        self.worker_root = self.f.tasks_dir
        self.config = self.root / ".factory/factory.yaml"
        shutil.copytree(
            ROOT, self.root / ".factory", ignore=shutil.ignore_patterns("__pycache__", ".venv")
        )
        profile = load_profile(self.config.parent / "project/project.yaml")
        for description in profile["data"].get("documents", {}).values():
            path = self.root / description["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("Fixture project reference")
        (self.root / "docs").mkdir(exist_ok=True)
        (self.root / "docs/README.md").write_text("Fixture project index")
        self.run_id = ""
        self.count = 0
        self.in_process = False
        self.first = "orders-load-01"
        self.second = "orders-show-02"
        self.make_tasks([self.first])
        self.author = ""

    def make_tasks(self, parents: list[str], *, missing: bool = False, cycle: bool = False) -> None:
        self.f.write_tasks(
            [
                self.f.task(self.first, depends_on=[self.second] if cycle else []),
                self.f.task(
                    self.second,
                    depends_on=parents,
                    acceptance_ids=["AC-01" if missing else "AC-02"],
                ),
            ]
        )
        plan = (
            PLAN.replace("payment-webview-trusted-ca", "orders-plan")
            .replace("revision: 1", "revision: 2")
            .replace("status: draft", "status: approved")
            .replace("approved_revision: none", "approved_revision: 2")
            .replace(
                "| CAP-01 | platform_plugin_api",
                "| CAP-02 | local_contract | Show the selected order | `project_fact`: card selection |\n| CAP-01 | platform_plugin_api",
            )
            .replace("- Out of scope:", "  - CAP-02 — show the selected order.\n- Out of scope:")
            .replace(
                "### Developer acceptance",
                "| AC-02 | CAP-02 | Selected order is shown | Open the selected order |\n\n### Developer acceptance",
            )
        )
        (self.root / "plan.md").write_text(plan)
        envelope = self.worker_root / "generated/task_result.json"
        data = json.loads(envelope.read_bytes())
        data["source_plan"]["hash"] = normalized_plan_hash(plan)
        envelope.write_text(json.dumps(data))

    def call(
        self,
        action: str,
        *args: str,
        ok: bool = True,
        request: str | None = None,
        fresh_process: bool = False,
    ) -> Any:
        self.count += 1
        cmd = [
            "decompose",
            "run",
            action,
            "--workspace",
            str(self.root),
            "--config",
            str(self.config),
            "--request",
            request or str(self.count),
            *args,
        ]
        if self.run_id:
            cmd += ["--run", self.run_id]
        if self.in_process and not fresh_process:
            result = invoke_cli(cmd, cwd=Path.cwd())
        else:
            result = subprocess.run([*CLI, *cmd], capture_output=True, text=True, check=False)
        self.assertEqual(0 if ok else 1, result.returncode, (result.stdout, result.stderr))
        payload = json.loads(result.stdout)
        if action == "validate" and ok:
            self.assertIn(f"Graph gate: {payload['status']}.", result.stderr)
            self.assertNotIn("Graph written to", result.stderr)
        else:
            self.assertEqual("", result.stderr)
        if not ok:
            self.assertEqual("decompose_run", payload["error"]["code"])
        return payload

    def initialize(self) -> None:
        self.run_id = self.call(
            "init",
            "--plan",
            "plan.md",
            "--destination",
            "docs/tasks/orders",
            "--authorization",
            "owner authorized decomposition of approved revision 2",
        )["run_id"]

    def begin(self) -> None:
        self.initialize()
        self.author = self.bind("author")

    def bind(self, handle: str) -> str:
        ticket = self.call("claim")["dispatch"]
        self.call("bind", "--dispatch", ticket, "--handle", handle)
        return str(ticket)

    def signal(self, ticket: str, *, count: int = 2) -> Any:
        # The worker can hash its delivery even when the JSON cannot be parsed.
        hashes = {
            path.relative_to(self.worker_root).as_posix(): sha256(path.read_bytes()).hexdigest()
            for path in sorted(self.worker_root.rglob("*"))
            if path.is_file()
        }
        done = {
            "status": "DONE",
            "staging_root": str(self.worker_root),
            "task_count": count,
            "blockers": [],
            "files": [{"path": k, "sha256": v} for k, v in hashes.items()],
        }
        path = self.root / "done"
        path.write_text(json.dumps(done))
        return self.call("manifest", "--dispatch", ticket, "--file", str(path))

    def files(self, ticket: str, names: list[str] | None = None) -> None:
        for name in names if names is not None else staged_manifest(self.worker_root)[0]:
            self.call(
                "deliver",
                "--dispatch",
                ticket,
                "--path",
                name,
                "--file",
                str(self.worker_root / name),
            )

    def verdict(self, ticket: str, *, approve: bool) -> tuple[Path, str]:
        packet = self.call("packet", "--dispatch", ticket, "--handle", "reviewer", "--json")
        self.assertIn("SEMANTIC_GAP", packet["returns"])
        payload = packet["review_request"]
        self.assertEqual(digest(payload), packet["request_hash"])
        self.assertEqual(sorted([self.first, self.second]), payload["task_ids"])
        report = {k: payload[k] for k in ("run_id", "role", "assignment_id", "reviewer_id")}
        report.update(
            request_hash=packet["request_hash"],
            verdict="APPROVE" if approve else "NEEDS_WORK",
            criteria=[
                evidence(k, "PASS", "Checked against the approved plan", ["plan.md"])
                for k in REVIEW_CRITERIA
            ],
            findings=[]
            if approve
            else [
                {
                    "id": "F1",
                    "blocking": True,
                    "message": "Second card requires the first",
                    "evidence": ["generated/02-orders-show.md"],
                }
            ],
        )
        file = self.root / ("verdict-" + ticket)
        if approve:
            file.write_text(json.dumps({**report, "request_hash": payload["artifact_hash"]}))
            rejected = self.call("report", "--dispatch", ticket, "--file", str(file), ok=False)
            self.assertIn("Stale reviewer request or assignment", rejected["error"]["message"])
        file.write_text(json.dumps(report))
        result = self.call("report", "--dispatch", ticket, "--file", str(file))
        self.assertEqual("PASS" if approve else "FAIL", result["status"])
        return file, payload["artifact_hash"]

    def test_invalid_delivery_returns_to_its_author_before_project_commands(self) -> None:
        self.in_process = True
        self.begin()
        self.files(self.author)
        envelope = "generated/task_result.json"
        card = "generated/02-orders-show.md"
        original = (self.worker_root / envelope).read_text()
        with patch("factory.decompose.generate_task_graph.check_decomposition_gates") as gates:
            for path, changed, count, expected in (
                (envelope, original, 1, "task_count"),
                (envelope, "{", 2, "task JSON"),
                (envelope, original, 3, "task_count"),
                (
                    card,
                    (self.worker_root / card)
                    .read_text()
                    .replace(f"Depends on:** {self.first}", "Depends on:** —"),
                    2,
                    "Depends on",
                ),
            ):
                (self.worker_root / path).write_text(changed)
                self.files(self.author, [path])
                self.signal(self.author, count=count)
                gate = self.call("validate")
                self.assertEqual("FAIL", gate["status"])
                self.assertIn(expected, str(gate["diagnostics"]))
                self.assertEqual([], gate["checks"])
                status = self.call("status")
                self.assertEqual(self.author, status["dispatch"]["dispatch"])
                self.assertTrue(status["needs_manifest"])
            gates.assert_not_called()
        self.make_tasks([self.first])
        self.files(self.author, [card])
        self.signal(self.author)
        self.assertEqual("PASS", self.call("validate")["status"])
        self.assertEqual("checked", self.call("status", fresh_process=True)["phase"])

    def test_partial_coverage_cycle_review_and_owned_publication(self) -> None:
        self.in_process = True
        self.make_tasks([], missing=True)
        self.begin()
        generation = self.call("packet", "--dispatch", self.author, "--handle", "author")
        self.assertNotIn("request_hash", generation)
        self.call(
            "note",
            "--dispatch",
            self.author,
            "--evidence",
            "Two drafted tasks in the worker checkout",
        )
        self.assertTrue(self.call("status")["needs_manifest"])
        partial = self.signal(self.author)
        self.assertEqual(3, len(partial["missing"]))
        self.files(self.author, [partial["missing"][0]])
        reopened = self.call("status", fresh_process=True)
        self.assertEqual(partial["missing"][1:], reopened["missing"])
        self.call("pause", "--evidence", "Worker connection interrupted")
        self.call("resume", fresh_process=True)
        self.files(self.author, partial["missing"][1:])
        gate = self.call("validate")
        self.assertEqual("FAIL", gate["status"])
        self.assertIn("coverage", str(gate["diagnostics"]).lower())
        self.assertEqual(self.author, self.call("status")["dispatch"]["dispatch"])
        self.make_tasks([self.first], cycle=True)
        self.files(self.author)
        self.signal(self.author)
        gate = self.call("validate")
        self.assertEqual("FAIL", gate["status"])
        self.assertTrue(gate["diagnostics"]["cycles"])
        self.make_tasks([])
        self.files(self.author)
        self.signal(self.author)
        self.assertEqual("PASS", self.call("validate")["status"])
        review = self.bind("reviewer")
        card = "generated/02-orders-show.md"
        envelope = "generated/task_result.json"
        rejected = self.call(
            "deliver",
            "--dispatch",
            review,
            "--path",
            card,
            "--file",
            str(self.worker_root / card),
            ok=False,
        )
        self.assertIn("Reviewer has read-only access", rejected["error"]["message"])
        original, _ = staged_manifest(self.worker_root)
        old, before = self.verdict(review, approve=False)
        self.call(
            "authorize-repair",
            "--actor",
            "reviewer",
            "--allow",
            card,
            "--allow",
            envelope,
            "--reference",
            "F1",
        )
        repair = self.bind("reviewer")
        repairing = self.call("packet", "--dispatch", repair, "--handle", "reviewer")
        self.assertNotIn("request_hash", repairing)
        first = "generated/01-orders-load.md"
        rejected = self.call(
            "deliver",
            "--dispatch",
            repair,
            "--path",
            first,
            "--file",
            str(self.worker_root / first),
            ok=False,
        )
        self.assertIn("File outside the repair assignment", rejected["error"]["message"])
        # Resubmitting the original set cannot consume the only repair assignment.
        self.signal(repair)
        unchanged = self.call("validate")
        self.assertEqual("FAIL", unchanged["status"])
        self.assertIn("did not change", str(unchanged["diagnostics"]))
        self.assertEqual(repair, self.call("status")["dispatch"]["dispatch"])
        self.make_tasks([self.first])
        self.files(repair, [card, envelope])
        self.signal(repair)
        self.assertEqual("PASS", self.call("validate")["status"])
        final = self.bind("reviewer")
        packet = self.call("packet", "--dispatch", final, "--handle", "reviewer")
        self.assertTrue(packet["review_request"]["repaired"])
        self.assertEqual(original, packet["review_request"]["author_manifest"])
        current, _ = staged_manifest(self.worker_root)
        self.assertNotEqual(original, current)
        self.assertEqual(current, packet["progress"]["received"])
        rejected = self.call("report", "--dispatch", final, "--file", str(old), ok=False)
        self.assertIn("Stale reviewer request or assignment", rejected["error"]["message"])
        _, after = self.verdict(final, approve=True)
        self.assertNotEqual(before, after)
        op = self.call("prepare-publication")
        target = self.root / op["destination"]
        staged = self.root / op["staged"]
        staged_inode = staged.stat().st_ino
        staged_files = {
            path.relative_to(staged): path.read_bytes()
            for path in staged.rglob("*")
            if path.is_file()
        }
        shutil.copytree(staged, target)
        inode = target.stat().st_ino
        rejected = self.call("publish", ok=False)
        self.assertIn("Foreign output at publication destination", rejected["error"]["message"])
        self.assertEqual(inode, target.stat().st_ino)
        foreign = target.with_name("foreign")
        target.rename(foreign)
        args = cli.build_parser().parse_args(
            ["publish", "--workspace", str(self.root), "--run", self.run_id, "--request", "install"]
        )
        with (
            patch.object(
                current_database().processes, "save", side_effect=RuntimeError("lost commit")
            ),
            self.assertRaisesRegex(RuntimeError, "lost commit"),
        ):
            cli.operate(args, "decompose")
        self.assertTrue((target / "epic.md").is_file())
        receipt = self.call("publish", request="install", fresh_process=True)
        replay = self.call("publish", request="install", fresh_process=True)
        self.assertEqual(receipt, replay)
        self.assertEqual(staged_inode, target.stat().st_ino)
        self.assertEqual(inode, foreign.stat().st_ino)
        self.assertEqual(
            staged_files,
            {
                path.relative_to(target): path.read_bytes()
                for path in target.rglob("*")
                if path.is_file()
            },
        )
        self.call("clean", fresh_process=True)
        self.assertFalse(staged.parent.exists())
        h = self.call("history", fresh_process=True)
        self.assertEqual([before, after], [r["basis"] for r in h["facts"]["reviews"]])
        self.assertEqual([self.first], h["facts"]["gate"]["tasks"][self.second]["depends_on"])
        self.assertEqual("completed", h["status"]["terminal"])
        graph = deepcopy(self.execution.g)
        task = graph["tasks"]["label"]
        graph.update(
            agents={}, nodes=[], tasks={key: deepcopy(task) for key in (self.first, self.second)}
        )
        for key, t in graph["tasks"].items():
            t["write_scope"] = [f"lib/{key}.py"]
            t["scope"] = t["write_scope"]
            t["required_checks"][0]["criteria"] = h["facts"]["gate"]["tasks"][key]["acceptance_ids"]
        graph["tasks"]["integration"] = {
            **deepcopy(task),
            "kind": "integration",
            "independent_review": True,
            "outcome": "Validate both orders tasks",
            "depends_on": [self.first, self.second],
            "acceptance_ids": ["AC-01", "AC-02"],
        }
        graph["tasks"]["integration"]["scope"] = [
            f"lib/{key}.py" for key in (self.first, self.second)
        ]
        graph["tasks"]["integration"]["required_checks"][0]["criteria"] = ["AC-01", "AC-02"]
        proposal = graph_inputs.propose_plan(
            self.root, graph, "request", "plan.md", decomposition_run=self.run_id
        )
        cmd = [
            *CLI,
            "workflow",
            "--workspace",
            str(self.root),
            "--config",
            str(self.implement_config),
        ]
        result = subprocess.run([*cmd, "init", proposal, "--json"], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        status = json.loads(subprocess.check_output([*cmd, "status", "--json"]))["result"]
        self.assertEqual(["work-" + self.first], status["runnable"])
        state = self.execution.ledger.read()
        self.assertEqual([self.first], state["graph"]["tasks"][self.second]["depends_on"])
        self.assertEqual(self.run_id, state["graph"]["sources"]["request"]["decomposition_run"])

    def test_replaying_a_claim_reconciles_only_the_original_worker(self) -> None:
        self.in_process = True
        self.initialize()
        first = self.call("claim", request="original")
        self.assertEqual(first["action"], "spawn")
        ticket = first["dispatch"]
        self.assertEqual(self.call("claim", request="observer")["action"], "reconcile")
        self.call("bind", "--dispatch", ticket, "--handle", "author")
        before = self.call("history")
        replay = self.call("claim", request="original", fresh_process=True)
        self.assertEqual(
            (replay["action"], replay["dispatch"], replay["status"], replay["handle"]),
            ("reconcile", ticket, "running", "author"),
        )
        self.assertEqual(replay["receipt"], first)
        self.assertEqual(self.call("claim", request="observer")["handle"], "author")
        self.call("claim", "--dispatch", ticket, request="original", ok=False)
        self.assertEqual(self.call("history"), before)

        self.call("stopped", "--dispatch", ticket, "--evidence", "Confirmed exit")
        replacement = self.bind("replacement")
        self.assertNotEqual(replacement, ticket)
        replay = self.call("claim", request="original")
        self.assertEqual(
            (replay["action"], replay["dispatch"], replay["status"]),
            ("reconcile", ticket, "failed"),
        )
        self.assertEqual(replay["receipt"], first)
        self.assertEqual(self.call("status")["dispatch"]["dispatch"], replacement)
        self.call("stopped", "--dispatch", replacement, "--evidence", "Confirmed exit")
        self.call("cancel", "--evidence", "Owner cancelled")
        self.assertEqual(self.call("claim", request="original"), replay)

    def test_replacement_author_cannot_approve_inherited_material(self) -> None:
        self.in_process = True
        self.make_tasks([], missing=True)
        self.begin()
        self.files(self.author)
        self.signal(self.author)
        self.assertEqual("FAIL", self.call("validate")["status"])
        self.call("stopped", "--dispatch", self.author, "--evidence", "Original worker stopped")
        replacement = self.bind("replacement")
        self.make_tasks([])
        self.files(replacement)
        self.signal(replacement)
        self.assertEqual("PASS", self.call("validate")["status"])
        ticket = self.call("claim")["dispatch"]
        for handle in ("author", "replacement"):
            rejected = self.call("bind", "--dispatch", ticket, "--handle", handle, ok=False)
            self.assertIn(
                "must be independent of every TaskDecomposer", rejected["error"]["message"]
            )
        self.call("bind", "--dispatch", ticket, "--handle", "independent")
        packet = self.call(
            "packet", "--dispatch", ticket, "--handle", "independent", fresh_process=True
        )
        self.assertEqual("replacement", packet["review_request"]["author_id"])

    def test_confirm_transferred_bytes_after_stop_before_done_signal(self) -> None:
        self.in_process = True
        self.begin()
        hashes, count = staged_manifest(self.worker_root)
        path = self.root / "observed-hashes"
        path.write_text(json.dumps(hashes))
        params = [
            "--file",
            str(path),
            "--evidence",
            "Coordinator verified the transferred set against the worker receipt",
        ]
        self.call(
            "note", "--dispatch", self.author, "--evidence", "Files saved in the worker workspace"
        )
        self.call("confirm-files", *params, ok=False)
        self.assertIn("Restore exact", self.call("status")["recovery"])
        self.files(self.author)
        self.call(
            "stopped", "--dispatch", self.author, "--evidence", "Worker exited before sending DONE"
        )
        wrong = self.root / "wrong-hashes"
        wrong.write_text(json.dumps(dict.fromkeys(hashes, "0" * 64)))
        rejected = self.call(
            "confirm-files",
            "--file",
            str(wrong),
            "--evidence",
            "Wrong capture",
            ok=False,
            fresh_process=True,
        )
        self.assertIn("must match every delivered byte", rejected["error"]["message"])
        confirmed = self.call("confirm-files", *params, fresh_process=True)
        self.assertEqual(count, confirmed["task_count"])
        self.assertEqual("PASS", self.call("validate")["status"])
        self.verdict(self.bind("reviewer"), approve=True)
        self.assertEqual(1, len(self.call("history", fresh_process=True)["attempts"]["generate"]))

    def test_code_drift_during_decomposition_checks_does_not_close_the_author(self) -> None:
        self.in_process = True
        self.begin()
        self.files(self.author)
        self.signal(self.author)
        repo = current_database().processes
        before = repo.get(self.root, self.run_id)
        package = self.config.parent / "tooling/factory"
        target = package / "context/context.py"
        original = target.read_bytes()

        def change_during_validation(*args: Any, **kwargs: Any) -> Any:
            result = write_graph(*args, **kwargs)
            target.write_bytes(original + b"\n# new context\n")
            return result

        with patch.object(engine, "PACKAGE", package):
            self.assertEqual(before.handlers, engine.handlers())
            with patch.object(bundle, "write_graph", side_effect=change_during_validation):
                result = self.call("validate", request="drift", ok=False)
            self.assertIn("handlers changed", result["error"]["message"])
            self.assertEqual(before, repo.get(self.root, self.run_id))
            target.write_bytes(original)
            result = self.call("validate", request="drift")
            self.assertEqual("PASS", result["status"])
            self.assertEqual(result, self.call("validate", request="drift"))

    def test_review_identity_includes_the_pinned_execution_code(self) -> None:
        self.in_process = True
        self.begin()
        self.files(self.author)
        self.signal(self.author)
        self.assertEqual("PASS", self.call("validate")["status"])
        ticket = self.bind("reviewer")
        run = current_database().processes.get(self.root, self.run_id)
        worker = engine.ticket(run, ticket)
        request = decompose.review_request(run, worker)
        self.assertEqual(request, decompose.review_request(run, worker))
        changed = run.model_copy(update={"handlers": {"tooling": "different"}})
        self.assertNotEqual(
            request["policy_hash"], decompose.review_request(changed, worker)["policy_hash"]
        )

    def test_reviewer_gap_returns_question_and_preserves_checked_bundle(self) -> None:
        self.in_process = True
        self.begin()
        self.files(self.author)
        self.signal(self.author)
        self.assertEqual("PASS", self.call("validate")["status"])
        ticket = self.bind("reviewer")
        packet = self.call("packet", "--dispatch", ticket, "--handle", "reviewer")
        self.call("report", "--dispatch", ticket, "--outcome", "SEMANTIC_GAP", ok=False)
        question = "Which source owns selection for AC-01?"
        inputs = {"REQUEST_ID": "gap-review", "QUESTION": question}
        command = [inputs.get(arg, arg) for arg in packet["returns"]["SEMANTIC_GAP"]]
        command.extend(["--workspace", str(self.root), "--config", str(self.config)])
        result = invoke_cli(command, cwd=Path.cwd())
        self.assertEqual(0, result.returncode, result.stdout)
        gap = json.loads(result.stdout)
        self.assertEqual("planning", gap["return_to"])
        self.assertEqual(question, gap["question"])
        self.assertEqual(packet["subject"]["source_lock"], gap["source"])
        self.assertEqual("planning", self.call("status")["action"])
        self.call("prepare-publication", ok=False)
        history = self.call("history", fresh_process=True)
        self.assertEqual(packet["files"], history["facts"]["files"])
        self.assertEqual(packet["subject"], history["subject"])
        self.assertFalse((self.root / "docs/tasks/orders").exists())

    def test_clean_candidate_skips_repair_and_semantic_gap_returns_to_planning(self) -> None:
        self.in_process = True
        unrelated = self.execution.init()
        self.begin()
        self.files(self.author)
        self.signal(self.author)
        self.assertEqual("PASS", self.call("validate")["status"])
        self.verdict(self.bind("reviewer"), approve=True)
        self.call("prepare-publication")
        self.call("publish", fresh_process=True)
        history = self.call("history", fresh_process=True)
        self.assertNotIn("repair", history["attempts"])
        self.assertEqual(2, history["subject"]["source_lock"]["plan_revision"])
        self.run_id = self.call(
            "init",
            "--plan",
            "plan.md",
            "--destination",
            "docs/tasks/new",
            "--authorization",
            "owner-2",
        )["run_id"]
        ticket = self.bind("another-author")
        gap = self.call(
            "report",
            "--dispatch",
            ticket,
            "--outcome",
            "SEMANTIC_GAP",
            "--evidence",
            "Which source owns selection?",
        )
        self.assertEqual("planning", gap["return_to"])
        self.assertEqual("planning", self.call("status", fresh_process=True)["action"])
        self.assertFalse((self.root / "docs/tasks/new").exists())
        self.assertEqual(unrelated, self.execution.ledger.read())
