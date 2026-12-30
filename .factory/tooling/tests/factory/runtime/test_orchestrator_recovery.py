"""Exercise recovery against a real workflow journal and isolated workers."""

import argparse
import json
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir
from copy import deepcopy
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path
from threading import Barrier, Event
from typing import IO, Any, Literal
from unittest.mock import MagicMock, patch

import pytest

from factory.adapters.acpx_adapter import install_connection, prepare_prompt, run_operation
from factory.contracts.admission import WorkerScope
from factory.contracts.runs import RunAddress
from factory.environment import settings, use_environment
from factory.isolated_runs import (
    receiver_driver,
    receiver_lifecycle,
    receiver_prepare,
    receiver_read,
)
from factory.isolated_runs.binding import CONTROL, Binding, Lease
from factory.isolated_runs.contracts import TerminalAuthority
from factory.project.contracts import ProjectCommand
from factory.runtime import graph_inputs, teacher, verifier, workflow_query
from factory.runtime.contracts import PilotQuestion, ReportDraft
from factory.runtime.scheduling.escalation_policy import RepairBudget
from factory.runtime.scheduling.teacher_dispatch import deliver
from factory.runtime.state_io import parse_report_draft
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_core import Invalid, atomic_json, graph_identity
from factory.runtime.workflow_sources import lock_source
from tests import CLI
from tests.factory.cli_invocation import invoke_cli
from tests.factory.runtime.workflow_fixture import REPORT_FULL_TEST, WorkflowFixture


@pytest.mark.level("integration")
class OrchestratorRecoveryTests(unittest.TestCase):
    def test_pilot_stop_and_archive_keep_historical_escalated_worker_identity(self) -> None:
        state: Any = self.f.ledger.read()
        run_id = state["run_id"]
        graph_before = deepcopy(state["graph"])
        node = next(row for row in graph_before["nodes"] if row["id"] == "write-label")
        old_agent = node["agent"]
        new_agent = old_agent + "-e1"
        next(row for row in state["graph"]["nodes"] if row["id"] == "write-label")["agent"] = (
            new_agent
        )
        state["graph"]["agents"][new_agent] = deepcopy(state["graph"]["agents"][old_agent])
        first, second = "a" * 32, "b" * 32

        def events(dispatch: str, agent: str) -> list[dict[str, Any]]:
            handle = f"{run_id}-{agent}-e0"
            key = graph_identity([run_id, dispatch, "prompt"])
            return [
                {"at": 1.0, "event": "reserved", "node": "write-label", "dispatch_id": dispatch},
                {
                    "at": 2.0,
                    "event": "bound",
                    "node": "write-label",
                    "dispatch_id": dispatch,
                    "handle": handle,
                },
                {
                    "at": 3.0,
                    "event": "transport_requested",
                    "node": "write-label",
                    "dispatch_id": dispatch,
                    "operation": "prompt",
                    "operation_key": key,
                    "session": handle,
                },
                {
                    "at": 4.0,
                    "event": "pilot_worker_stopped",
                    "node": "write-label",
                    "dispatch_id": dispatch,
                    "status": "effects_stopped",
                    "operation_key": key,
                    "generation": 0,
                    "handle": handle,
                    "evidence": "proof-" + dispatch,
                },
                {"at": 5.0, "event": "finished", "node": "write-label", "dispatch_id": dispatch},
            ]

        state["events"] = [
            *events(first, old_agent),
            {"at": 6.0, "event": "correction_graph", "previous_graph": graph_before},
            *events(second, new_agent),
        ]
        state["nodes"]["write-label"].update(status="done", dispatch_id=second)
        scope = WorkerScope(
            address=RunAddress(factory_id="fixture", run_id=run_id),
            resource_id="fixture",
            start_attempt_id="c" * 32,
        )
        leases = [
            Lease(run_id=run_id, dispatch=dispatch, pool="pilot") for dispatch in (first, second)
        ]
        for snapshot in (state, deepcopy(state)):
            self.assertFalse(receiver_driver.pilot_stop_pending(snapshot))
            self.assertEqual({first, second}, set(receiver_read.pilot_settled_workers(snapshot)))
            evidence = receiver_read._pilot_worker_evidence(snapshot, scope, leases, stopped=True)
            self.assertEqual(
                ["effects_stopped", "effects_stopped"], [item.status for item in evidence]
            )
            self.assertEqual([first, second], [item.ticket.dispatch_id for item in evidence])
        for index, field, wrong in (
            (1, "handle", "other"),
            (2, "session", "other"),
            (3, "generation", 1),
            (3, "dispatch_id", "d" * 32),
        ):
            altered = deepcopy(state)
            altered["events"][index][field] = wrong
            self.assertTrue(receiver_driver.pilot_stop_pending(altered))
            self.assertNotIn(first, receiver_read.pilot_settled_workers(altered))
            self.assertIn(second, receiver_read.pilot_settled_workers(altered))

    def setUp(self) -> None:
        f = self.f = WorkflowFixture(self.addCleanup, programmatic=True)
        f.batch()
        f.require_fixture_review()
        f.g["agents"]["second-author"] = {"role": "implementer", "profile": "implementer"}
        f.g["tasks"]["second"].update(
            depends_on=[], scope=["lib/second.dart"], independent_review=True
        )
        f.g["tasks"]["integrated"]["scope"].append("lib/second.dart")
        (f.root / "lib/second.dart").write_text("before")
        commands: list[ProjectCommand] = [
            {
                "id": f"{task_id}-behavior",
                "kind": "tests",
                "level": "slice",
                "for": {"paths_any": [path]},
                "method": f"Check declared behavior in {path}",
                "execution": {
                    "argv": [
                        sys.executable,
                        "-c",
                        f"from pathlib import Path; assert 'label' in Path({path!r}).read_text(); "
                        + REPORT_FULL_TEST,
                    ],
                    "cwd": ".",
                    "timeout_seconds": 10,
                },
            }
            for task_id, path in (("label", "lib/example.dart"), ("second", "lib/second.dart"))
        ]
        commands.append(
            {
                "id": "integrated-behavior",
                "kind": "tests",
                "level": "final",
                "method": "Check both accepted labels on the integration candidate",
                "execution": {
                    "argv": [
                        sys.executable,
                        "-c",
                        "from pathlib import Path; "
                        "assert Path('lib/example.dart').read_text() == 'Approved label'; "
                        "assert Path('lib/second.dart').read_text() == 'Corrected label'; "
                        + REPORT_FULL_TEST,
                    ],
                    "cwd": ".",
                    "timeout_seconds": 10,
                },
            }
        )
        f.register_checks(*commands)
        nodes = {n["id"]: n for n in f.g["nodes"]}
        nodes["write-second"].update(agent="second-author", depends_on=[], owns=["lib/second.dart"])
        nodes["accept-second"]["depends_on"] = ["review-second"]
        f.g["nodes"].append(
            {
                **nodes["review-label"],
                "id": "review-second",
                "task": "second",
                "depends_on": ["verify-second"],
            }
        )
        self.config_path = f.config_file(lambda c: c["execution"].update(workspace="shared"))
        self.packets: dict[str, Any] = {}
        self.dispatches: dict[str, str] = {}
        proposal_id = graph_inputs.propose(f.root, graph_inputs.PROPOSAL.validate_python(f.g))
        self.run_id = self.call("workflow", "init", proposal_id)["run_id"]

    def invoke(self, family: str, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                *CLI,
                family,
                "--workspace",
                str(self.f.root),
                "--config",
                str(self.config_path),
                *args,
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    def call(self, family: str, *args: str) -> Any:
        run = self.invoke(family, *args)
        self.assertEqual(0, run.returncode, f"{args}: {run.stderr}")
        return json.loads(run.stdout)["result"]

    def start(self, node: str, ticket: str | None = None) -> dict[str, Any]:
        ticket = ticket or self.call("workflow", "status")["assignment_tickets"][node]
        self.call("workflow", "claim", node, "--ticket", ticket)
        packet = self.call("workflow", "packet", node)
        self.call(
            "workflow",
            "bind",
            node,
            "handle-" + packet["node"]["agent"],
            packet["model"]["id"] or "fixture-default",
            "--dispatch",
            packet["dispatch_id"],
        )
        self.packets[node] = packet
        self.dispatches[node] = packet["dispatch_id"]
        assert isinstance(packet, dict)
        return packet

    def draft(self, node: str, **fields: Any) -> str:
        return graph_inputs.draft_report(self.f.root, self.report_draft(node, **fields))

    def report_draft(self, node: str, **fields: Any) -> ReportDraft:
        packet = self.packets[node]
        raw = {
            key: packet[key]
            for key in ("run_id", "dispatch_id", "source_hash", "node_id", "task_id", "slice_id")
        }
        raw.update(
            terminal=True,
            outcome="PASS",
            summary=f"Finished {node}",
            checks=[],
            stage_result="WRITES_READY" if node.startswith("write-") else "VERIFIED",
        )
        if node.startswith("write-"):
            raw["write_result"] = {
                "code": packet["node"]["owns"],
                "tests": [f"{packet['task_id']}-behavior"],
                "docs_current": "Internal fixture label only.",
            }
        raw.update(fields)
        return parse_report_draft(raw)

    def finish(self, node: str, *receipts: str, **fields: Any) -> str:
        draft_id = self.draft(node, **fields)
        prepared = self.call("workflow", "prepare-report", node, draft_id, *receipts)
        self.assertEqual(self.dispatches[node], prepared["dispatch_id"])
        self.call("workflow", "finish", node, prepared["report_id"])
        report_id = prepared["report_id"]
        assert isinstance(report_id, str)
        return report_id

    def test_lost_native_launch_and_cancellation(self) -> None:
        node = "write-label"
        ticket = self.call("workflow", "status")["assignment_tickets"][node]
        first = self.call("workflow", "claim", node, "--ticket", ticket)
        state = self.f.ledger.read()
        profile = state["config"]["profiles"][state["nodes"][node]["profile"]]
        model = state["config"]["models"][profile["model"]]
        self.assertEqual(
            {
                "action": "spawn",
                "runner": "native",
                "model_id": model["id"],
                "effort": model.get("effort"),
                "handle": None,
                "dispatch_id": ticket,
            },
            first["delivery"],
        )
        self.call(
            "workflow", "unknown", node, "Native host lost launch response", "--dispatch", ticket
        )
        replay = self.call("workflow", "claim", node, "--ticket", ticket)
        self.assertNotIn("delivery", replay)
        self.assertEqual("reconcile", replay["action"])
        self.assertEqual("unknown", self.call("workflow", "status")["dispatches"][node]["status"])
        self.assertNotEqual(
            0, self.invoke("workflow", "archive", "cancelled", "Owner stopped").returncode
        )
        self.call(
            "workflow",
            "resolve",
            node,
            "blocked",
            "Host confirmed worker stopped",
            "--dispatch",
            ticket,
        )
        self.call("workflow", "archive", "cancelled", "Owner stopped")
        status = self.call("workflow", "status")
        self.assertEqual("cancelled", status["run_status"])
        self.assertEqual("skipped", status["after_archive"]["status"])
        self.assertFalse(status["assignment_tickets"])

    def test_saved_report_does_not_release_live_writer_lease(self) -> None:
        node = "write-label"
        packet = self.start(node)
        dispatch = packet["dispatch_id"]
        control = self.f.root / "control"
        leases = control / "leases"
        leases.mkdir(parents=True)
        atomic_json(
            control / "start.json",
            Binding.model_validate(
                {
                    "run_id": self.run_id,
                    "workspace": str(self.f.root.resolve()),
                    "config_path": str(self.config_path.relative_to(self.f.root)),
                    "task": "factory-pilot:sha256:" + "a" * 64,
                    "mode": "worktree",
                    "pilot_bundle_sha256": "a" * 64,
                }
            ).model_dump(),
        )
        lease = Lease(run_id=self.run_id, dispatch=dispatch, pool="native")
        atomic_json(leases / f"{dispatch}.request", lease.model_dump())
        atomic_json(leases / f"{dispatch}.granted", lease.model_dump())
        path = self.f.root / "lib/example.dart"
        path.write_text("Approved label")
        with subprocess.Popen(
            [
                sys.executable,
                "-c",
                "from pathlib import Path; import sys; "
                "print('ready', flush=True); input(); Path(sys.argv[1]).write_text('late write')",
                str(path),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as writer:
            try:
                assert writer.stdout is not None and writer.stdin is not None
                self.assertEqual("ready\n", writer.stdout.readline())
                self.finish(node)
                with self.f.ledger.locked():
                    state = self.f.ledger.read()
                    self.f.ledger.save(
                        state,
                        "transport_returned",
                        node=node,
                        dispatch_id=dispatch,
                        operation="cancel",
                        exit_code=0,
                    )
                ordinary = self.f.root / "ordinary-control"
                (ordinary / "leases").mkdir(parents=True)
                atomic_json(
                    ordinary / "start.json",
                    Binding(
                        run_id=self.run_id,
                        workspace=str(self.f.root.resolve()),
                        config_path=str(self.config_path.relative_to(self.f.root)),
                        task="ordinary task",
                        mode="worktree",
                    ).model_dump(),
                )
                atomic_json(ordinary / "leases" / f"{dispatch}.request", lease.model_dump())
                atomic_json(ordinary / "leases" / f"{dispatch}.granted", lease.model_dump())
                ordinary_observation = receiver_read.observe(ordinary)
                self.assertIn(dispatch, ordinary_observation.settled_workers)
                self.assertIn(dispatch, ordinary_observation.obsolete_workers)
                observation = receiver_read.observe(control)
                self.assertIsNone(writer.poll())
                self.assertNotIn(dispatch, observation.settled_workers)
                self.assertNotIn(dispatch, observation.obsolete_workers)
                writer.stdin.write("continue\n")
                writer.stdin.flush()
                self.assertEqual(0, writer.wait(timeout=20))
            finally:
                if writer.poll() is None:
                    writer.kill()
        self.assertEqual("late write", path.read_text())
        self.assertNotIn(dispatch, receiver_read.observe(control).settled_workers)
        self.assertNotIn(dispatch, receiver_read.observe(control).obsolete_workers)
        invalid = Binding.model_validate(
            {
                "run_id": self.run_id,
                "workspace": str(self.f.root.resolve()),
                "config_path": str(self.config_path.relative_to(self.f.root)),
                "task": "factory-pilot:sha256:" + "a" * 64,
                "mode": "worktree",
            }
        )
        atomic_json(control / "start.json", invalid.model_dump())
        with self.assertRaises(ValueError):
            receiver_read.observe(control)

    def test_pilot_bundle_requires_explicit_binding_and_unchanged_bytes(self) -> None:
        from factory.runtime.graph_inputs import load_pilot_bundle, pilot_digest

        graph = deepcopy(self.f.g)
        source_file = self.f.root / "pilot-source.md"
        source_file.write_text("Approved fixture source")
        for source in graph["sources"].values():
            source.pop("text", None)
            source["path"] = "pilot-source.md"
            locked = lock_source(self.f.root, source)
            source.update(content_hash=locked["content_hash"], hash=locked["hash"])
        payload = json.dumps(graph, sort_keys=True).encode()
        checksum = sha256(payload).hexdigest()
        pilot_dir = self.f.root / ".factory" / "pilot"
        pilot_dir.mkdir(parents=True)
        bundle = pilot_dir / f"{checksum}.json"
        bundle.write_bytes(payload)
        token = f"factory-pilot:sha256:{checksum}"
        self.assertIsNone(pilot_digest("ordinary task", None))
        self.assertEqual(checksum, pilot_digest(token, checksum))
        with self.assertRaises(ValueError):
            pilot_digest(token, None)
        with self.assertRaises(ValueError):
            pilot_digest(token, "b" * 64)
        self.assertEqual(graph, load_pilot_bundle(self.f.root, token, checksum))
        with self.assertRaises(ValueError):
            load_pilot_bundle(self.f.root, token, "b" * 64)
        with self.assertRaises(ValueError):
            load_pilot_bundle(self.f.root, "ordinary task", checksum)
        source_file.write_text("Changed fixture source")
        with self.assertRaises(ValueError):
            load_pilot_bundle(self.f.root, token, checksum)
        source_file.write_text("Approved fixture source")
        bundle.write_bytes(payload + b" ")
        with self.assertRaises(ValueError):
            load_pilot_bundle(self.f.root, token, checksum)

    def test_concurrent_pilot_starts_have_one_runtime_owner(self) -> None:
        control = self.f.root / "pilot-control"
        control.mkdir()
        checksum = "a" * 64
        atomic_json(
            control / "start.json",
            {
                "run_id": self.run_id,
                "workspace": str(self.f.root.resolve()),
                "config_path": str(self.config_path.relative_to(self.f.root)),
                "task": f"factory-pilot:sha256:{checksum}",
                "mode": "worktree",
                "pilot_bundle_sha256": checksum,
            },
        )
        entered = Event()
        release = Event()
        effects: list[str] = []

        def hold(*args: Any, **kwargs: Any) -> None:
            effects.append("dispatch")
            entered.set()
            if not release.wait(20):
                raise TimeoutError("runtime barrier timed out")

        try:
            with (
                patch.object(
                    receiver_lifecycle,
                    "validate_settings",
                    return_value={"implement": {"pilot_bundle_sha256": checksum}},
                ),
                patch.object(receiver_lifecycle, "load_pilot_bundle", return_value=self.f.g),
                patch.object(receiver_driver, "Ledger") as ledger_type,
                patch.object(receiver_driver, "drive_pilot_attempt", side_effect=hold),
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                ledger = ledger_type.return_value
                ledger.runs.has_current.return_value = True
                ledger.read.return_value = {
                    "run_id": self.run_id,
                    "revision": 1,
                    "status": "active",
                    "pilot_bundle_sha256": checksum,
                    "events": [],
                    "graph": {"nodes": [{"id": "write-label", "stage": "work"}]},
                    "nodes": {"write-label": {"status": "running"}},
                }
                first = pool.submit(receiver_lifecycle.start, control)
                self.assertTrue(entered.wait(20))
                second = pool.submit(receiver_lifecycle.start, control)
                second.result(timeout=20)
                self.assertEqual(["dispatch"], effects)
                release.set()
                first.result(timeout=20)
        finally:
            release.set()

    def test_pilot_rejects_ledger_bound_to_another_bundle(self) -> None:
        control = self.f.root / "pilot-control"
        control.mkdir()
        checksum = "a" * 64
        atomic_json(
            control / "start.json",
            {
                "run_id": self.run_id,
                "workspace": str(self.f.root.resolve()),
                "config_path": str(self.config_path.relative_to(self.f.root)),
                "task": f"factory-pilot:sha256:{checksum}",
                "mode": "worktree",
                "pilot_bundle_sha256": checksum,
            },
        )
        with (
            patch.object(
                receiver_lifecycle,
                "validate_settings",
                return_value={"implement": {"pilot_bundle_sha256": checksum}},
            ),
            patch.object(receiver_lifecycle, "load_pilot_bundle", return_value=self.f.g),
            patch.object(receiver_driver, "Ledger") as ledger_type,
            patch.object(receiver_driver, "drive_pilot_attempt") as drive,
        ):
            ledger_type.return_value.runs.has_current.return_value = True
            ledger_type.return_value.read.return_value = {
                "run_id": self.run_id,
                "revision": 1,
                "pilot_bundle_sha256": "b" * 64,
            }
            with self.assertRaises(ValueError):
                receiver_lifecycle.start(control)
            drive.assert_not_called()

    def test_configured_preparatory_roles_receive_scoped_assignments(self) -> None:
        def invoke_in_process(family: str, *args: str) -> subprocess.CompletedProcess[str]:
            return invoke_cli(
                [
                    family,
                    "--workspace",
                    str(self.f.root),
                    "--config",
                    str(self.config_path),
                    *args,
                ],
                cwd=Path.cwd(),
            )

        graph = self.f.g
        prep = ("code-explorer", "bug-hunter", "doc-writer")
        nodes = graph["nodes"]
        for role in prep:
            graph["agents"][role] = {"role": role, "profile": role}
            nodes.append(
                {
                    "id": role,
                    "task": "label",
                    "stage": "explore",
                    "agent": role,
                    "depends_on": [],
                    "owns": [],
                    "resources": [],
                }
            )
        next(n for n in nodes if n["id"] == "write-label")["depends_on"] = list(prep)
        for role, invoke in (
            ("architect", self.invoke),
            ("task-decomposer", invoke_in_process),
            ("task-reviewer", invoke_in_process),
            ("reviewer", invoke_in_process),
        ):
            with self.subTest(forbidden_role=role):
                graph["agents"]["code-explorer"] = {"role": role, "profile": role}
                rejected = graph_inputs.propose(
                    self.f.root, graph_inputs.PROPOSAL.validate_python(graph)
                )
                result = invoke("workflow", "revise", rejected, "Check role boundaries")
                self.assertEqual(1, result.returncode, result.stderr)
                self.assertEqual("", result.stdout)
                self.assertIn(f"Role outside Implement workflow: {role}", result.stderr)
        graph["agents"]["code-explorer"] = {"role": "code-explorer", "profile": "code-explorer"}
        proposal = graph_inputs.propose(self.f.root, graph_inputs.PROPOSAL.validate_python(graph))
        revised = invoke_in_process(
            "workflow", "revise", proposal, "Authorize scoped preparatory readings"
        )
        self.assertEqual(0, revised.returncode, revised.stderr)
        self.assertEqual("", revised.stderr)
        self.assertEqual({"ok": True, "result": None}, json.loads(revised.stdout))

        diagnosis_material = [
            {
                "kind": "reproduction",
                "observation": "Fixture label differs",
                "paths": ["lib/example.dart"],
            },
            {
                "kind": "cause",
                "observation": "Inspected label literal",
                "paths": ["lib/example.dart"],
            },
        ]
        for role in prep:
            with self.subTest(role=role):
                packet = self.start(role)
                self.assertEqual(role, packet["node"]["agent"])
                self.assertEqual(role, packet["role"])
                self.assertEqual([], packet["node"]["owns"])
                if role == prep[-1]:
                    self.assertNotIn("write-label", self.f.ledger.next_actions()["runnable"])
                if role == "bug-hunter":
                    self.finish(
                        role,
                        stage_result="ROOT_CAUSE_FOUND",
                        role_material=diagnosis_material,
                    )
                else:
                    self.finish(
                        role, stage_result="EXPLORED", evidence=f"{role} inspected its task scope"
                    )
        diagnosis = self.f.ledger.read()["nodes"]["bug-hunter"]["report"]
        self.assertEqual("ROOT_CAUSE_FOUND", diagnosis["stage_result"])
        self.assertEqual(diagnosis_material, diagnosis["role_material"])
        self.assertIn("write-label", self.call("workflow", "status")["runnable"])

    def bind_assignment(self, node: str) -> dict[str, Any]:
        packet = self.f.ledger.packet(node)
        self.f.ledger.bind(
            node,
            "handle-" + packet["node"]["agent"],
            packet["model"]["id"] or "fixture-default",
            expected_dispatch=packet["dispatch_id"],
        )
        self.packets[node] = packet
        self.dispatches[node] = packet["dispatch_id"]
        return packet

    def start_assignment(self, node: str) -> dict[str, Any]:
        self.f.claim(node)
        return self.bind_assignment(node)

    def finish_assignment(self, node: str, *receipt_ids: str, **fields: Any) -> None:
        draft = self.report_draft(node, **fields)
        report = self.f.ledger.prepare_report(node, draft, list(receipt_ids))
        self.f.ledger.finish(node, report)

    def test_managed_graph_yields_a_waiting_ticket_to_independent_work(self) -> None:
        from factory.runtime.implement_runtime import drive_managed_worktree_graph

        ledger = self.f.ledger
        ticket = ledger.next_actions()["assignment_tickets"]["write-label"]
        sequence: list[str] = []
        admitted = False
        done = False

        def await_grant() -> None:
            nonlocal admitted
            self.assertFalse(admitted)
            self.assertEqual("done", ledger.read()["nodes"]["write-second"]["status"])
            self.assertEqual(ticket, ledger.next_actions()["assignment_tickets"]["write-label"])
            sequence.append("grant")
            admitted = True

        def drive(node: str) -> bool:
            nonlocal done
            if node == "write-label":
                sequence.append(node)
                if not admitted:
                    return True
                self.assertEqual(ticket, self.start_assignment(node)["dispatch_id"])
                done = True
                return False
            if node == "write-second":
                sequence.append(node)
                self.start_assignment(node)
                (self.f.root / "lib/second.dart").write_text("Independent label")
                self.finish_assignment(node)
                return False
            return True

        drive_managed_worktree_graph(
            ledger,
            drive,
            stopped=lambda: done,
            finalize=lambda: self.fail("Incomplete graph cannot archive"),
            await_admission=await_grant,
        )
        self.assertEqual(["write-label", "write-second", "grant", "write-label"], sequence)
        self.assertEqual(
            [ticket],
            [
                event["dispatch_id"]
                for event in ledger.read()["events"]
                if event["event"] == "reserved" and event.get("node") == "write-label"
            ],
        )

    def test_managed_review_resumes_after_a_provisional_publication(self) -> None:
        from factory.runtime.implement_runtime import drive_managed_worktree_graph

        ledger = MagicMock(spec=Ledger)
        ledger.root = self.f.root
        node = "review-label"
        review_id = "code-review-" + "a" * 28
        snapshot = "b" * 64
        ledger.read.return_value = {
            "events": [],
            "status": "active",
            "final_review": {"launch": "auto"},
            "graph": {"nodes": [{"id": node, "stage": "review"}]},
            "nodes": {node: {"status": "pending"}},
        }
        ledger.active_commands.return_value = {}
        ledger.next_actions.return_value = {
            "acceptance": [],
            "completion_eligible": False,
            "assignment_tickets": {},
            "verification_tickets": {},
            "verification_repairs": {},
            "review_commands": {node: ["review-sync"]},
        }
        provisional = {
            "run_id": review_id,
            "terminal": None,
            "checks": {"current-tooling-lint": "PASS", "current-tooling-check": "PASS"},
            "commands": [["review", "run", "prepare-rules", "--run", review_id]],
            "publication": {"reference": {"version": 1, "snapshot_id": snapshot}},
        }
        terminal = {**provisional, "terminal": "completed", "commands": []}
        ledger.sync_review.side_effect = [provisional, terminal]
        drive = MagicMock(return_value="progress")
        with patch(
            "factory.runtime.implement_runtime.verifier.candidate_identity", return_value=snapshot
        ):
            drive_managed_worktree_graph(
                ledger,
                lambda _: self.fail("Verifier must wait for the accepted Review report"),
                stopped=lambda: False,
                finalize=lambda: self.fail("A Review receipt cannot finalize Implement"),
                drive_review=drive,
            )
        drive.assert_called_once_with(review_id)
        self.assertEqual(
            [(node,), (node,)], [call.args for call in ledger.sync_review.call_args_list]
        )

    def test_recovery_concurrent_claims_and_disjoint_writes(self) -> None:
        ledger = self.f.ledger
        tickets = ledger.next_actions()["assignment_tickets"]
        barrier = Barrier(4)

        def claim(node: str) -> tuple[str, subprocess.CompletedProcess[str]]:
            barrier.wait(timeout=20)
            return node, self.invoke("workflow", "claim", node, "--ticket", tickets[node])

        writers = ["write-label", "write-second"]
        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(claim, writers * 2))
        successes = []
        rejected = []
        for node, response in responses:
            if response.returncode == 0:
                successes.append((node, json.loads(response.stdout)["result"]))
            else:
                self.assertIn("QUEUED_COPY", response.stderr)
                rejected.append(node)
        [(winner, launch)] = [item for item in successes if "delivery" in item[1]]
        [(replayed_node, replay)] = [item for item in successes if "delivery" not in item[1]]
        loser = next(node for node in writers if node != winner)
        self.assertEqual(tickets[winner], launch["delivery"]["dispatch_id"])
        self.assertEqual(winner, replayed_node)
        self.assertEqual("reconcile", replay["action"])
        self.assertTrue(replay["replayed"])
        self.assertEqual(tickets[winner], replay["dispatch_id"])
        self.assertEqual([loser, loser], rejected)
        self.assertEqual({winner}, set(ledger.next_actions()["dispatches"]))

        # One live writer per physical checkout, even with disjoint owns.
        labels = {"write-label": "Approved label", "write-second": "Draft label"}
        prior = None
        for node in (winner, loser):
            packet = self.bind_assignment(node) if node == winner else self.start_assignment(node)
            (path,) = packet["node"]["owns"]
            with subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "from pathlib import Path; import sys; Path(sys.argv[1]).write_text(input())",
                    path,
                ],
                cwd=self.f.root,
                stdin=subprocess.PIPE,
                text=True,
            ) as worker:
                try:
                    self.assertEqual("running", ledger.next_actions()["dispatches"][node]["status"])
                    self.assertIsNone(worker.poll())
                    if node == winner:
                        with self.assertRaisesRegex(Invalid, "QUEUED_COPY"):
                            ledger.claim(loser, ticket=tickets[loser])
                    worker.communicate(labels[node], timeout=20)
                    self.assertEqual(0, worker.returncode)
                finally:
                    if worker.poll() is None:
                        worker.kill()
            if prior is not None:
                with self.assertRaisesRegex(Invalid, "Stale report identity"):
                    ledger.finish(node, prior)
            prior = ledger.prepare_report(node, self.report_draft(node), [])
            ledger.finish(node, prior)

        self.assertEqual("Approved label", (self.f.root / "lib/example.dart").read_text())
        self.assertEqual("Draft label", (self.f.root / "lib/second.dart").read_text())
        self.assertEqual(
            [winner, loser],
            [event["node"] for event in ledger.read()["events"] if event["event"] == "reserved"],
        )

    def test_recovery_lost_cli_responses_commit_each_report_transition_once(self) -> None:
        node = "write-label"
        packet = self.start_assignment(node)
        (self.f.root / "lib/example.dart").write_text("Approved label")
        draft_id = self.draft(node)

        # Each CLI invocation is a new process. Ignore the first prepare and finish responses.
        prepared = self.invoke("workflow", "prepare-report", node, draft_id)
        self.assertEqual(0, prepared.returncode, prepared.stderr)
        resumed = Ledger(self.f.root)
        submission = resumed.next_actions()["dispatches"][node]["submission"]
        report_id = submission["report_id"]
        self.assertEqual(
            report_id,
            self.call("workflow", "prepare-report", node, draft_id)["report_id"],
        )
        finished = self.invoke("workflow", "finish", node, report_id)
        self.assertEqual(0, finished.returncode, finished.stderr)
        before = resumed.next_actions()["verification_tickets"]
        self.assertIn("verify-label", before)
        self.call("workflow", "finish", node, report_id)
        self.assertEqual(before, resumed.next_actions()["verification_tickets"])
        self.assertEqual("done", resumed.read()["nodes"][node]["status"])
        self.assertEqual(
            ["report_submitted", "finished"],
            [
                event["event"]
                for event in resumed.read()["events"]
                if event.get("dispatch_id") == packet["dispatch_id"]
                and event["event"] in {"report_submitted", "finished"}
            ],
        )

    def test_recovery_repair_preserves_sibling_and_teaches_accepted_versions(self) -> None:
        ledger = self.f.ledger
        for node, path, contents in (
            ("write-label", "lib/example.dart", "Approved label"),
            ("write-second", "lib/second.dart", "Draft label"),
        ):
            self.start_assignment(node)
            (self.f.root / path).write_text(contents)
            self.finish_assignment(node)
        self.assertEqual("PASS", self.f.verify()["outcome"])
        old_ticket = ledger.next_actions()["verification_tickets"]["verify-second"]
        old_verification = self.f.verify("verify-second")
        self.assertEqual("PASS", old_verification["outcome"])
        old_receipt = old_verification["receipts"]["second-behavior"]
        self.start_assignment("review-label")
        self.assertNotIn("review-second", ledger.next_actions()["assignment_tickets"])
        self.finish_assignment("review-label", verdict="APPROVE", findings=[])
        ledger.accept("accept-label")
        sibling = ledger.read()["nodes"]["accept-label"]
        self.start_assignment("review-second")
        initial_review = self.dispatches["review-second"]
        self.finish_assignment(
            "review-second",
            outcome="FAIL",
            verdict="NEEDS_WORK",
            findings=[
                dict(
                    id="REV-1",
                    status="open",
                    blocking=True,
                    owner_role="implementer",
                    summary="Incorrect second label",
                    evidence="Observed Draft label",
                )
            ],
            evidence="Label mismatch",
        )
        [route] = ledger.next_actions()["repair_routes"]["review-second"]
        self.assertEqual(
            ("retry", "write-second", initial_review),
            (route["action"], route["node_id"], route["evidence"]["dispatch_id"]),
        )
        ledger.retry(
            route["node_id"],
            route["stage"],
            "Resolve REV-1",
            "Writer and Judge returned",
            expected_dispatch=route["dispatch_id"],
            evidence_dispatch=route["evidence"]["dispatch_id"],
        )
        repair = self.start_assignment("write-second")
        (self.f.root / "lib/second.dart").write_text("Corrected label")
        self.finish_assignment(
            "write-second",
            finding_updates=[dict(id="REV-1", status="ready", evidence="Corrected second label")],
        )
        replay = ledger.claim("write-second", ticket=repair["dispatch_id"])
        self.assertTrue(replay["replayed"])
        self.assertEqual(self.dispatches["write-second"], replay["dispatch_id"])
        self.assertNotIn("delivery", replay)
        preserved = workflow_query.explain(
            ledger, "review-label", self.dispatches["review-label"], None
        )
        self.assertTrue(preserved["current"])
        self.assertEqual(1, preserved["attempt"])
        self.assertEqual("APPROVE", preserved["report"]["report"]["verdict"])
        self.assertEqual(sibling, ledger.read()["nodes"]["accept-label"])

        with self.assertRaisesRegex(Invalid, "stale verification ticket"):
            ledger.verify("verify-second", old_ticket)
        latest = self.f.verify("verify-second")
        self.assertEqual("PASS", latest["outcome"])
        receipt = latest["receipts"]["second-behavior"]
        self.assertNotEqual(old_receipt, receipt)
        judge = self.start_assignment("review-second")
        self.assertEqual(
            [receipt],
            [
                check["execution_id"]
                for check in judge["dependency_results"]["verify-second"]["verification_receipts"]
            ],
        )
        self.finish_assignment(
            "review-second",
            verdict="APPROVE",
            findings=[dict(id="REV-1", status="fixed", evidence="Verified corrected label")],
        )
        ledger.accept("accept-second")
        self.assertEqual("PASS", self.f.verify("verify-all")["outcome"])
        self.start_assignment("review-all")
        self.finish_assignment(
            "review-all",
            verdict="APPROVE",
            findings=[
                dict(
                    task_id="second",
                    id="REV-1",
                    status="fixed",
                    evidence="Integrated check verified the repaired branch",
                )
            ],
        )
        ledger.accept("accept-all")
        self.assertTrue(ledger.next_actions()["completion_eligible"])
        self.assertEqual(
            ["accept-label", "accept-second", "accept-all"],
            [event["node"] for event in ledger.read()["events"] if event["event"] == "accepted"],
        )
        ledger.archive("completed", "Both labels accepted")
        final = ledger.next_actions()["after_archive"]
        self.assertEqual("ready", final["status"])
        event = final["event_id"]

        job = teacher.packet(self.f.root, event, jobs=ledger.jobs)["event"]
        assert isinstance(job, dict)
        reviewed = {
            node: ref["dispatch_id"]
            for incident in job["incidents"].values()
            for node, ref in incident["accepted_reports"].items()
        }
        judge_history = {
            ref["dispatch_id"]
            for incident in job["incidents"].values()
            for ref in incident["reports"]
            if ref["node_id"] == "review-second"
        }
        self.assertEqual({initial_review, reviewed["review-second"]}, judge_history)
        self.assertNotEqual(initial_review, reviewed["review-second"])
        self.assertEqual(self.dispatches, reviewed)


@pytest.mark.level("integration")
class PilotRecoveryTests(unittest.TestCase):
    def test_pilot_recovery_keeps_original_dispatched_prompt_after_interruption(self) -> None:
        from factory.database.sqlite.isolated_run_registry import Registry
        from factory.database.sqlite.workflow_db import database
        from factory.isolated_runs import cli as runs_cli
        from factory.isolated_runs.archive_files import ResultReceipt
        from factory.isolated_runs.contracts import CollectionGrant, Request, Run
        from factory.isolated_runs.diagnostics import recover_run
        from factory.isolated_runs.host import Host
        from factory.paths import FACTORY_ROOT
        from factory.runtime.implement_runtime import (
            AttemptAddress,
            CessationObservation,
            drive_pilot_attempt,
        )

        f = WorkflowFixture(self.addCleanup, programmatic=True)
        f.fake_acp()
        install_connection(f.config, f.root, "zcode")
        checksum = "a" * 64
        f.ledger.init(f.g, f.config, pilot_bundle_sha256=checksum)
        f.claim("write-label")
        prepared = prepare_prompt(f.ledger, "write-label")
        calls: list[list[str]] = []

        def transport(
            argv: list[str], *, cwd: Path, stdout: IO[str], stderr: IO[str], check: Literal[False]
        ) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            if "prompt" in argv:
                (cwd / "lib/example.dart").write_text("worker received once")
                raise RuntimeError("fixture disconnect after worker effect")
            return subprocess.CompletedProcess(argv, 0)

        run_operation(f.ledger, "write-label", "create", run=transport)
        f.ledger.bind(
            "write-label",
            prepared["session"],
            f.config["models"]["glm-5-3"]["id"] or "fixture-default",
        )
        with self.assertRaisesRegex(RuntimeError, "fixture disconnect"):
            run_operation(f.ledger, "write-label", "prompt", run=transport)
        before = len(calls)
        resumed = Ledger(f.root)
        drive_pilot_attempt(resumed, "write-label", run=transport)
        drive_pilot_attempt(Ledger(f.root), "write-label", run=transport)
        state = resumed.read()["nodes"]["write-label"]
        self.assertEqual(before, len(calls))
        self.assertEqual("unknown", state["status"])
        self.assertEqual(prepared["dispatch_id"], state["dispatch_id"])
        self.assertEqual(prepared["session"], state["handle"])
        self.assertEqual("worker received once", (f.root / "lib/example.dart").read_text())
        marker = f.root / "controlled-writer-result"
        writer = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import pathlib, sys; sys.stdin.readline(); "
                "pathlib.Path(sys.argv[1]).write_text('done')",
                str(marker),
            ],
            stdin=subprocess.PIPE,
        )
        self.addCleanup(lambda: writer.kill() if writer.poll() is None else None)

        class ControlledObserver:
            def __init__(self, kind: str, foreign: str | None = None) -> None:
                self.kind = kind
                self.foreign = foreign

            def observe(self, address: AttemptAddress) -> CessationObservation | None:
                if self.kind == "unknown":
                    return None
                if self.foreign == "dispatch":
                    address = replace(address, dispatch_id="f" * 32)
                elif self.foreign == "run":
                    address = replace(address, run_id="run-ffffffffffff")
                elif self.foreign == "operation":
                    address = replace(address, operation_key="e" * 64)
                elif self.foreign == "handle":
                    address = replace(address, handle="foreign-session")
                elif self.foreign == "generation":
                    address = replace(address, generation=address.generation + 1)
                if (
                    self.kind == "effects_stopped"
                    and self.foreign is None
                    and writer.poll() is None
                ):
                    return None
                return CessationObservation(address, self.kind, "controlled-proof-1")

        controller_root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        control = controller_root / "pilot-control"
        control.mkdir()
        atomic_json(
            control / "start.json",
            Binding.model_validate(
                {
                    "run_id": resumed.read()["run_id"],
                    "workspace": str(f.root.resolve()),
                    "config_path": ".factory/factory.yaml",
                    "task": f"factory-pilot:sha256:{checksum}",
                    "mode": "worktree",
                    "pilot_bundle_sha256": checksum,
                }
            ).model_dump(),
        )
        leases = control / "leases"
        leases.mkdir()
        lease = Lease(
            run_id=resumed.read()["run_id"], dispatch=prepared["dispatch_id"], pool="zcode"
        )
        atomic_json(leases / f"{lease.dispatch}.request", lease.model_dump())
        definition = (FACTORY_ROOT / "graphs" / "isolated-run.yaml").read_text()
        request = Request(key="controlled-recovery", task="controlled recovery")
        from tests.factory.isolated_runs.test_registry import bind_fixture_receipt

        host_run = Run(
            id=lease.run_id,
            request=request,
            definition=definition,
            definition_sha256=sha256(definition.encode()).hexdigest(),
            pilot_bundle_sha256=checksum,
            profile_id="recovery-fixture",
            collection=CollectionGrant(allowed=False, policy_sha256="0" * 64),
            config_path=".factory/factory.yaml",
            mode="worktree",
            stage="observe",
            reserved=True,
            created_at=1.0,
            prepared_at=1.0,
            resource_id=str(f.root.resolve()),
        )
        registry = Registry(controller_root)
        registry.submit(request, host_run.config_path, lambda: host_run)
        host = Host(controller_root)
        environment = MagicMock()
        environment.directory = control
        environment.reconcile.return_value = f.root.resolve()
        environment.observe.return_value.process = "running"
        successor_request = Request(key="controlled-successor", task="successor")
        successor_run = host_run.model_copy(
            update={"id": "run-ffffffffffff", "request": successor_request}
        )
        registry.submit(successor_request, successor_run.config_path, lambda: successor_run)
        successor = Lease(run_id=successor_run.id, dispatch="c" * 32, pool=lease.pool)
        successor_control = controller_root / "successor-control"
        (successor_control / "leases").mkdir(parents=True)
        successor_environment = MagicMock(directory=successor_control)
        with patch("factory.isolated_runs.host.load_worker_limits", return_value={"zcode": 1}):
            host.admit_workers(host_run, environment)
            atomic_json(
                successor_control / "leases" / f"{successor.dispatch}.request",
                successor.model_dump(),
            )
            host.admit_workers(successor_run, successor_environment)
        self.assertTrue((leases / f"{lease.dispatch}.granted").is_file())
        successor_grant = successor_control / "leases" / f"{successor.dispatch}.granted"
        self.assertFalse(successor_grant.exists())

        def monitor() -> None:
            environment.observe.return_value = receiver_read.observe(control)
            with (
                patch.object(host, "apply_view", return_value=host_run),
                patch.object(host, "sample", return_value=host_run),
                patch.object(host, "hold"),
            ):
                host.monitor(host_run, environment, f.root, 0)
            environment.observe.return_value = MagicMock(process="running")

        def statuses() -> dict[str, str]:
            with database(controller_root) as db:
                return dict(db.execute("SELECT dispatch_id, status FROM worker_requests"))

        with patch("factory.isolated_runs.diagnostics.Environment", return_value=environment):
            environment.cessation_observer.return_value = ControlledObserver("unknown")
            recover_run(controller_root, registry, host_run)
            monitor()
            environment.cessation_observer.return_value = ControlledObserver("cancel_ack")
            recover_run(controller_root, registry, host_run)
            monitor()
            for foreign in ("run", "dispatch", "operation", "handle", "generation"):
                with self.subTest(foreign=foreign), self.assertRaises(ValueError):
                    environment.cessation_observer.return_value = ControlledObserver(
                        "effects_stopped", foreign
                    )
                    recover_run(controller_root, registry, host_run)
                monitor()
                self.assertEqual(statuses()[lease.dispatch], "granted")
                self.assertEqual(statuses()[successor.dispatch], "waiting")
            self.assertEqual("unknown", resumed.read()["nodes"]["write-label"]["status"])
            environment.cessation_observer.return_value = ControlledObserver("effects_stopped")
            recover_run(controller_root, registry, host_run)
            monitor()
            self.assertEqual(statuses()[lease.dispatch], "granted")
            self.assertNotIn(lease.dispatch, receiver_read.observe(control).settled_workers)
            environment.observe.return_value.process = "unknown"
            with self.assertRaisesRegex(ValueError, "Runtime identity is unknown"):
                recover_run(controller_root, registry, host_run)
            self.assertEqual("unknown", resumed.read()["nodes"]["write-label"]["status"])

        parser = runs_cli.build_parser(argparse.ArgumentParser())
        stop = parser.parse_args(["stop", host_run.id, "owner requested stop"])
        recover = parser.parse_args(["recover", host_run.id])
        self.assertFalse((control / "coordinator.pid").exists())
        atomic_json(control / "receiver.exited", {"exit_code": 0})

        def call(
            resource: Path, action: str, reason: str, *, checkpoint: Callable[[], None]
        ) -> str:
            checkpoint()
            self.assertEqual(f.root.resolve(), resource)
            self.assertEqual("stop", action)
            return receiver_lifecycle.stop(control, reason).model_dump_json()

        environment.call.side_effect = call
        environment.observe.side_effect = lambda resource: receiver_read.observe_view(control)
        receipt = None

        def accept_fixture(run: Run) -> None:
            nonlocal receipt
            receipt = bind_fixture_receipt(controller_root, run.transition("retained"))

        def ready_fixture(
            root: Path, run_id: str, *, result_id: str, observed: Run
        ) -> ResultReceipt:
            assert receipt is not None
            self.assertEqual(root, controller_root)
            self.assertEqual((run_id, result_id), (receipt.owner.run_id, receipt.result_id))
            self.assertEqual((observed.id, observed.result_id), (run_id, result_id))
            return receipt

        with (
            patch("factory.isolated_runs.cli.wake"),
            patch("factory.isolated_runs.host.Environment", return_value=environment),
            patch("factory.isolated_runs.diagnostics.Environment", return_value=environment),
            patch("factory.isolated_runs.host.load_worker_limits", return_value={"zcode": 1}),
            patch.object(host, "archive", side_effect=accept_fixture),
            patch("factory.isolated_runs.host.ready_result", side_effect=ready_fixture),
        ):
            runs_cli._operation(controller_root, stop)
            with self.assertRaisesRegex(ValueError, "stop has not reached the Runtime"):
                runs_cli._operation(controller_root, recover)
            host.tick(registry.get(host_run.id), 0)
            self.assertTrue((control / "stop.json").is_file())
            self.assertIsNone(registry.get(host_run.id).result)
            for kind, proof_foreign in (
                ("unknown", None),
                ("cancel_ack", None),
                ("effects_stopped", "dispatch"),
                ("effects_stopped", None),
            ):
                with self.subTest(stopped=True, proof=kind, foreign=proof_foreign):
                    environment.cessation_observer.return_value = ControlledObserver(
                        kind, proof_foreign
                    )
                    if proof_foreign is None:
                        runs_cli._operation(controller_root, recover)
                    else:
                        with self.assertRaisesRegex(ValueError, "belongs to another attempt"):
                            runs_cli._operation(controller_root, recover)
                    runs_cli._operation(controller_root, stop)
                    host.tick(registry.get(host_run.id), 0)
                    host.admit_workers(successor_run, successor_environment)
                    self.assertIsNone(writer.poll())
                    self.assertIsNone(registry.get(host_run.id).result)
                    self.assertEqual("stop", registry.get(host_run.id).operation)
                    self.assertEqual("unknown", resumed.read()["nodes"]["write-label"]["status"])
                    self.assertEqual(
                        statuses(), {lease.dispatch: "granted", successor.dispatch: "waiting"}
                    )
                    self.assertFalse(successor_grant.exists())

            writer.communicate(input=b"continue\n", timeout=10)
            self.assertEqual(0, writer.returncode)
            self.assertEqual("done", marker.read_text())
            runs_cli._operation(controller_root, recover)
            runs_cli._operation(controller_root, recover)
            with use_environment({**settings(), CONTROL: str(control)}):
                with self.assertRaisesRegex(ValueError, "Stop was recorded"):
                    run_operation(resumed, "write-label", "prompt", run=transport)
            self.assertEqual(before, len(calls))
            for stage in ("stop", "archive", "record-outcome"):
                current = registry.get(host_run.id)
                self.assertEqual(stage, current.operation)
                if stage == "archive":
                    runs_cli._operation(controller_root, recover)
                host.tick(current, 0)
            current = registry.get(host_run.id)
            self.assertIsNotNone(current.finished_at)
            assert current.result is not None
            self.assertEqual("cancelled", current.result.outcome)
            host.admit_workers(successor_run, successor_environment)
            runs_cli._operation(controller_root, stop)
            runs_cli._operation(controller_root, recover)
            host.tick(registry.get(host_run.id), 0)
            with patch("factory.isolated_runs.host.atomic_json", wraps=atomic_json) as write_grant:
                host.admit_workers(successor_run, successor_environment)
                write_grant.assert_not_called()
        self.assertEqual(statuses(), {lease.dispatch: "released", successor.dispatch: "granted"})
        self.assertTrue(successor_grant.is_file())
        archived = resumed.history.archived_state(resumed.root, host_run.id)
        events = [event for event in archived["events"] if event["event"] == "pilot_worker_stopped"]
        self.assertEqual(1, len(events))
        self.assertEqual(prepared["dispatch_id"], events[0]["dispatch_id"])
        self.assertEqual(prepared["session"], events[0]["handle"])
        self.assertTrue(events[0]["operation_key"])
        self.assertEqual("blocked", archived["nodes"]["write-label"]["status"])
        observation = receiver_read.observe(control)
        self.assertEqual([lease.dispatch], observation.settled_workers)
        self.assertNotIn(lease.dispatch, observation.obsolete_workers)

    def test_pilot_dispatch_binds_observed_session_and_never_repeats_lost_prompt(self) -> None:
        from factory.runtime.implement_runtime import drive_pilot_attempt

        f = WorkflowFixture(self.addCleanup, programmatic=True)
        f.fake_acp()
        install_connection(f.config, f.root, "zcode")
        f.init()
        calls: list[list[str]] = []
        model = f.config["models"]["glm-5-3"]["id"]

        def transport(
            argv: list[str], *, cwd: Path, stdout: IO[str], stderr: IO[str], check: Literal[False]
        ) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            if argv[-2] == "show":
                stdout.write(
                    json.dumps(
                        {"name": argv[-1], "cwd": str(cwd), "acpx": {"current_model_id": model}}
                    )
                )
            if "prompt" in argv:
                (cwd / "lib/example.dart").write_text("received once")
                raise RuntimeError("fixture disconnect after worker effect")
            return subprocess.CompletedProcess(argv, 0)

        with self.assertRaisesRegex(RuntimeError, "fixture disconnect"):
            drive_pilot_attempt(f.ledger, "write-label", run=transport)
        before = len(calls)
        drive_pilot_attempt(Ledger(f.root), "write-label", run=transport)
        self.assertEqual(before, len(calls))
        self.assertEqual(1, sum("prompt" in call for call in calls))
        self.assertEqual("unknown", f.ledger.read()["nodes"]["write-label"]["status"])
        self.assertEqual("received once", (f.root / "lib/example.dart").read_text())

    def test_pilot_does_not_recreate_session_after_lost_create_result(self) -> None:
        from factory.runtime.implement_runtime import drive_pilot_attempt

        f = WorkflowFixture(self.addCleanup, programmatic=True)
        f.fake_acp()
        install_connection(f.config, f.root, "zcode")
        f.init()
        creations: list[str] = []

        def transport(
            argv: list[str], *, cwd: Path, stdout: IO[str], stderr: IO[str], check: Literal[False]
        ) -> subprocess.CompletedProcess[str]:
            if "new" in argv:
                creations.append(argv[-1])
                raise RuntimeError("fixture disconnect after session start")
            return subprocess.CompletedProcess(argv, 0)

        with self.assertRaisesRegex(RuntimeError, "fixture disconnect"):
            drive_pilot_attempt(f.ledger, "write-label", run=transport)
        drive_pilot_attempt(Ledger(f.root), "write-label", run=transport)
        attempt = f.ledger.read()["nodes"]["write-label"]
        self.assertEqual("unknown", attempt["status"])
        self.assertNotIn("handle", attempt)
        self.assertEqual(1, len(creations))

    def test_pilot_does_not_resend_after_worker_receipt_before_ack(self) -> None:
        from factory.runtime.implement_runtime import drive_pilot_attempt

        f = WorkflowFixture(self.addCleanup, programmatic=True)
        f.fake_acp()
        install_connection(f.config, f.root, "zcode")
        f.init()
        receipts: list[str] = []
        model = f.config["models"]["glm-5-3"]["id"]

        def transport(
            argv: list[str], *, cwd: Path, stdout: IO[str], stderr: IO[str], check: Literal[False]
        ) -> subprocess.CompletedProcess[str]:
            if argv[-2] == "show":
                stdout.write(
                    json.dumps(
                        {"name": argv[-1], "cwd": str(cwd), "acpx": {"current_model_id": model}}
                    )
                )
            if "prompt" in argv:
                receipts.append("worker accepted packet")
                raise RuntimeError("fixture disconnect before transport acknowledgement")
            return subprocess.CompletedProcess(argv, 0)

        with self.assertRaisesRegex(RuntimeError, "fixture disconnect"):
            drive_pilot_attempt(f.ledger, "write-label", run=transport)
        drive_pilot_attempt(Ledger(f.root), "write-label", run=transport)
        self.assertEqual(["worker accepted packet"], receipts)
        self.assertEqual("unknown", f.ledger.read()["nodes"]["write-label"]["status"])

    def test_pilot_proves_noncreation_before_external_launch(self) -> None:
        from factory.isolated_runs.diagnostics import recover_run

        f = WorkflowFixture(self.addCleanup, programmatic=True)
        f.fake_acp()
        checksum = "b" * 64
        f.ledger.init(f.g, f.config, pilot_bundle_sha256=checksum)
        f.claim("write-label")
        dispatch_id = f.ledger.read()["nodes"]["write-label"]["dispatch_id"]
        f.ledger.unknown(
            "write-label", "Runtime stopped before launch", expected_dispatch=dispatch_id
        )
        control = f.root / "pilot-control"
        control.mkdir()
        atomic_json(
            control / "start.json",
            Binding.model_validate(
                {
                    "run_id": f.ledger.read()["run_id"],
                    "workspace": str(f.root.resolve()),
                    "config_path": ".factory/factory.yaml",
                    "task": f"factory-pilot:sha256:{checksum}",
                    "mode": "worktree",
                    "pilot_bundle_sha256": checksum,
                }
            ).model_dump(),
        )

        leases = control / "leases"
        leases.mkdir()
        lease = Lease(run_id=f.ledger.read()["run_id"], dispatch=dispatch_id, pool="zcode")
        atomic_json(leases / f"{dispatch_id}.request", lease.model_dump())
        atomic_json(leases / f"{dispatch_id}.granted", lease.model_dump())
        run = MagicMock()
        run.id = f.ledger.read()["run_id"]
        run.intake = None
        run.reader_recovery = None
        run.reason = None
        run.pilot_bundle_sha256 = checksum
        run.mode = "worktree"
        run.finished_at = None
        run.result = None
        run.stop_reason = None
        environment = MagicMock()
        environment.directory = control
        environment.reconcile.return_value = f.root.resolve()
        environment.observe.return_value.process = "running"
        with patch("factory.isolated_runs.diagnostics.Environment", return_value=environment):
            with self.assertRaisesRegex(ValueError, "dispatch"):
                recover_run(
                    f.root, MagicMock(), run, verify_unstarted="write-label", dispatch_id="f" * 32
                )
            self.assertEqual("unknown", f.ledger.read()["nodes"]["write-label"]["status"])
            self.assertNotIn(dispatch_id, receiver_read.observe(control).settled_workers)
            for _ in range(2):
                recover_run(
                    f.root,
                    MagicMock(),
                    run,
                    verify_unstarted="write-label",
                    dispatch_id=dispatch_id,
                )
        state = f.ledger.read()
        self.assertEqual("blocked", state["nodes"]["write-label"]["status"])
        self.assertFalse(any(event["event"] == "transport_requested" for event in state["events"]))
        self.assertEqual([dispatch_id], receiver_read.observe(control).settled_workers)
        self.assertEqual(
            1, sum(event["event"] == "pilot_worker_stopped" for event in state["events"])
        )

    def test_pilot_rejects_noncreation_after_create_intent(self) -> None:
        from factory.runtime.implement_runtime import reconcile_pilot_unstarted

        f = WorkflowFixture(self.addCleanup, programmatic=True)
        f.fake_acp()
        install_connection(f.config, f.root, "zcode")
        checksum = "b" * 64
        f.ledger.init(f.g, f.config, pilot_bundle_sha256=checksum)
        f.claim("write-label")
        prepare_prompt(f.ledger, "write-label")

        def interrupted(
            argv: list[str], *, cwd: Path, stdout: IO[str], stderr: IO[str], check: Literal[False]
        ) -> subprocess.CompletedProcess[str]:
            raise RuntimeError("create may have started")

        with self.assertRaisesRegex(RuntimeError, "create may have started"):
            run_operation(f.ledger, "write-label", "create", run=interrupted)
        dispatch_id = f.ledger.read()["nodes"]["write-label"]["dispatch_id"]
        self.assertEqual("unknown", f.ledger.read()["nodes"]["write-label"]["status"])
        control = f.root / "pilot-control"
        control.mkdir()
        atomic_json(
            control / "start.json",
            Binding.model_validate(
                {
                    "run_id": f.ledger.read()["run_id"],
                    "workspace": str(f.root.resolve()),
                    "config_path": ".factory/factory.yaml",
                    "task": f"factory-pilot:sha256:{checksum}",
                    "mode": "worktree",
                    "pilot_bundle_sha256": checksum,
                }
            ).model_dump(),
        )

        with use_environment({**settings(), CONTROL: str(control)}):
            self.assertFalse(reconcile_pilot_unstarted(f.ledger, "write-label", dispatch_id))
        state = f.ledger.read()
        self.assertEqual("unknown", state["nodes"]["write-label"]["status"])
        self.assertFalse(any(event["event"] == "pilot_worker_stopped" for event in state["events"]))

    def test_pilot_applies_worker_report_once_after_verified_worker_stop(self) -> None:
        self._pilot_report_reconciliation(stopping=False)

    def test_terminal_cancellation_removes_owned_proof_and_preserves_neighbor_delivery(
        self,
    ) -> None:
        from factory.runtime.implement_runtime import (
            issue_pilot_answer,
            open_pilot_question,
            record_pilot_answer,
        )

        attempts = []
        for _ in range(2):
            fixture = WorkflowFixture(self.addCleanup, programmatic=True)
            fixture.init()
            fixture.start("write-label")
            dispatch_id = fixture.ledger.read()["nodes"]["write-label"]["dispatch_id"]
            question = open_pilot_question(fixture.ledger, "write-label", dispatch_id, "Choose")
            record_pilot_answer(
                fixture.ledger,
                question["id"],
                "owner-answer",
                "Continue",
                False,
                dispatch_id,
                question["epoch"],
            )
            issued = issue_pilot_answer(fixture.ledger, question["id"])
            assert issued is not None
            proof = Path(issued[1])
            self.addCleanup(proof.unlink, missing_ok=True)
            attempts.append((fixture.ledger, dispatch_id, question["id"], proof))
        (ledger, dispatch, question_id, proof), (neighbor, _, neighbor_id, neighbor_proof) = (
            attempts
        )
        neighbor_bytes = neighbor_proof.read_bytes()
        with self.assertRaisesRegex(Invalid, "Outstanding runtime work"):
            ledger.archive("cancelled", "Owner stopped")
        self.assertTrue(proof.exists())
        ledger.unknown("write-label", "Runtime interrupted", expected_dispatch=dispatch)
        ledger.resolve(
            "write-label", "blocked", "Fixture confirmed cessation", expected_dispatch=dispatch
        )
        archive = ledger.archive("cancelled", "Owner stopped")
        self.assertEqual(archive, ledger.archive("cancelled", "Owner stopped"))
        self.assertFalse(proof.exists())
        self.assertEqual("unknown", ledger.read()["pilot_questions"][question_id]["delivery"])
        self.assertEqual(neighbor_bytes, neighbor_proof.read_bytes())
        self.assertEqual("unknown", neighbor.read()["pilot_questions"][neighbor_id]["delivery"])

    def test_pilot_restores_durable_prompt_result_without_resending(self) -> None:
        from factory.adapters.acpx_adapter import reconcile_pilot_prompt
        from factory.runtime.implement_runtime import (
            AttemptAddress,
            CessationObservation,
            _attempt_address,
            _reconcile_pilot_attempt,
            drive_pilot_attempt,
        )

        f = WorkflowFixture(self.addCleanup, programmatic=True)
        f.fake_acp()
        install_connection(f.config, f.root, "zcode")
        checksum = "c" * 64
        f.ledger.init(f.g, f.config, pilot_bundle_sha256=checksum)
        model = f.config["models"]["glm-5-3"]["id"]
        calls: list[list[str]] = []

        def transport(
            argv: list[str], *, cwd: Path, stdout: IO[str], stderr: IO[str], check: Literal[False]
        ) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            if argv[-2] == "show":
                stdout.write(
                    json.dumps(
                        {"name": argv[-1], "cwd": str(cwd), "acpx": {"current_model_id": model}}
                    )
                )
            if "prompt" in argv:
                stdout.write("worker ")
                stderr.write("diagnostic ")
                (cwd / "lib/example.dart").write_text("completed worker effect")
                draft = f.report("write-label")
                del draft["files"]
                f.ledger.prepare_report("write-label", draft, [], submit=True)
                raise RuntimeError("result lost after worker finished")
            return subprocess.CompletedProcess(argv, 0)

        with self.assertRaisesRegex(RuntimeError, "result lost"):
            drive_pilot_attempt(f.ledger, "write-label", run=transport)
        state = f.ledger.read()
        request = next(
            event
            for event in reversed(state["events"])
            if event["event"] == "transport_requested" and event.get("operation") == "prompt"
        )
        address = _attempt_address(f.ledger, "write-label")
        result = {
            "attempt": asdict(address),
            "step": "prompt",
            "exit_code": 0,
            "stdout": "worker completed\n",
            "stderr": "diagnostic complete\n",
            "prompt_sha256": sha256(Path(request["argv"][-1]).read_bytes()).hexdigest(),
        }
        control = f.root / "pilot-control"
        control.mkdir()
        atomic_json(
            control / "start.json",
            Binding(
                run_id=state["run_id"],
                workspace=str(f.root.resolve()),
                config_path=".factory/factory.yaml",
                task=f"factory-pilot:sha256:{checksum}",
                mode="worktree",
                pilot_bundle_sha256=checksum,
            ).model_dump(),
        )

        class Stopped:
            def observe(self, current: AttemptAddress) -> CessationObservation:
                return CessationObservation(current, "effects_stopped", "durable-proof")

        with use_environment({**settings(), CONTROL: str(control)}):
            with self.assertRaisesRegex(ValueError, "packet differs"):
                reconcile_pilot_prompt(
                    Ledger(f.root), "write-label", {**result, "prompt_sha256": "f" * 64}
                )
            self.assertTrue(reconcile_pilot_prompt(Ledger(f.root), "write-label", result))
            self.assertTrue(reconcile_pilot_prompt(Ledger(f.root), "write-label", result))
            self.assertTrue(_reconcile_pilot_attempt(Ledger(f.root), "write-label", Stopped()))
            drive_pilot_attempt(Ledger(f.root), "write-label", run=transport)
        final = f.ledger.read()
        self.assertEqual("done", final["nodes"]["write-label"]["status"])
        self.assertEqual(1, sum("prompt" in argv for argv in calls))
        (returned,) = [
            event
            for event in final["events"]
            if event["event"] == "transport_returned" and event.get("operation") == "prompt"
        ]
        for key in ("node", "dispatch_id", "operation_key", "session", "stdout", "stderr"):
            self.assertEqual(request[key], returned[key])
        for kind, original, recovered, partial, complete in (
            (
                "stdout",
                request["stdout"],
                returned["recovered_stdout"],
                b"worker ",
                result["stdout"],
            ),
            (
                "stderr",
                request["stderr"],
                returned["recovered_stderr"],
                b"diagnostic ",
                result["stderr"],
            ),
        ):
            assert isinstance(complete, str)
            self.assertNotEqual(original, recovered)
            self.assertEqual(partial, (f.root / original).read_bytes())
            exported = f.root / f"original-{kind}"
            f.ledger.history.export(f.root, state["run_id"], original, exported)
            self.assertEqual(partial, exported.read_bytes())
            exported = f.root / f"recovered-{kind}"
            f.ledger.history.export(f.root, state["run_id"], recovered, exported)
            self.assertEqual(complete.encode("utf-8"), exported.read_bytes())

    def test_pilot_reconciles_effort_and_failed_prompt_streams_exactly_once(self) -> None:
        for capture in ("interrupted", "uncommitted", "returned"):
            with self.subTest(capture=capture):
                self._reconcile_effort_and_prompt_failure(capture=capture)

    def _reconcile_effort_and_prompt_failure(self, *, capture: str) -> None:
        from factory.adapters import acpx_adapter
        from factory.adapters.acpx_adapter import TransportAttempt, reconcile_pilot_prompt
        from factory.runtime.implement_runtime import _attempt_address, drive_pilot_attempt
        from factory.runtime.workflow_config import load_config

        f = WorkflowFixture(self.addCleanup, programmatic=True)
        model = "openrouter/z-ai/glm-5.3"
        calls: list[str] = []

        def configure(raw: dict[str, Any]) -> None:
            raw["acpx"]["command"] = sys.executable
            raw["acpx"]["connections"]["opencode"] = {
                "command": sys.executable,
                "args": ["acp"],
                "max_parallel_agents": 1,
            }
            raw["adapters"]["opencode"] = {
                **raw["adapters"]["zcode"],
                "harness": "opencode",
                "connection": "opencode",
            }
            raw["models"]["openrouter-fixture"] = {
                "id": model,
                "effort": "max",
                "adapter": "opencode",
            }
            raw["agent_workers"]["implementer"]["profiles"]["implementer"]["model"] = (
                "openrouter-fixture"
            )

        f.config = load_config(f.config_file(configure))
        install_connection(f.config, f.root, "opencode")
        f.ledger.init(f.g, f.config, pilot_bundle_sha256="c" * 64)

        def transport(
            argv: list[str], *, cwd: Path, stdout: IO[str], stderr: IO[str], check: Literal[False]
        ) -> subprocess.CompletedProcess[str]:
            if argv[-2] == "show":
                stdout.write(
                    json.dumps(
                        {"name": argv[-1], "cwd": str(cwd), "acpx": {"current_model_id": model}}
                    )
                )
            if "effort" in argv:
                calls.append("effort")
                stdout.write("effort output\n")
            if "prompt" in argv:
                calls.append("prompt")
                stdout.write("prompt output\n")
                stderr.write("prompt failed\n")
                if capture == "interrupted":
                    raise RuntimeError("Runtime lost the terminal result")
                return subprocess.CompletedProcess(argv, 1)
            return subprocess.CompletedProcess(argv, 0)

        record_outcome = acpx_adapter._record_outcome

        def record(ledger: Ledger, attempt: TransportAttempt, exit_code: int | None) -> bool:
            if attempt.operation == "prompt" and capture == "uncommitted":
                raise RuntimeError("Runtime lost the terminal result before journaling")
            return record_outcome(ledger, attempt, exit_code)

        if capture == "returned":
            drive_pilot_attempt(f.ledger, "write-label", run=transport)
        else:
            with (
                patch.object(acpx_adapter, "_record_outcome", side_effect=record),
                self.assertRaisesRegex(RuntimeError, "lost the terminal result"),
            ):
                drive_pilot_attempt(f.ledger, "write-label", run=transport)
        resumed = Ledger(f.root)
        state = resumed.read()
        address = _attempt_address(resumed, "write-label")
        request = next(
            event
            for event in state["events"]
            if event["event"] == "transport_requested" and event.get("operation") == "prompt"
        )
        if capture == "uncommitted":
            self.assertIsNone(
                resumed.history.stored_evidence(
                    f.root, address.run_id, request["stdout"], allow_loose=True
                )
            )
        scope = {"attempt": asdict(address), "group_identity": "protected group"}
        prompt = {
            **scope,
            "step": "prompt",
            "exit_code": 1,
            "stdout": "prompt output\n",
            "stderr": "prompt failed\n",
            "prompt_sha256": sha256(Path(request["argv"][-1]).read_bytes()).hexdigest(),
        }
        effort = {
            **scope,
            "step": "set-effort",
            "exit_code": 0,
            "stdout": "effort output\n",
            "stderr": "",
            "prompt_sha256": None,
        }
        with self.assertRaisesRegex(ValueError, "effort result differs"):
            reconcile_pilot_prompt(
                resumed,
                "write-label",
                prompt,
                effort_response={**effort, "attempt": asdict(replace(address, generation=1))},
            )
        for _ in range(2):
            self.assertTrue(
                reconcile_pilot_prompt(resumed, "write-label", prompt, effort_response=effort)
            )
        with self.assertRaisesRegex(ValueError, "conflicts with the recorded return"):
            reconcile_pilot_prompt(
                resumed, "write-label", {**prompt, "stdout": "changed"}, effort_response=effort
            )

        state = resumed.read()
        (outcome,) = [
            event
            for event in state["events"]
            if event["event"] == "transport_returned" and event.get("operation") == "prompt"
        ]
        self.assertEqual(1, outcome["exit_code"])
        self.assertEqual("unknown", state["nodes"]["write-label"]["status"])
        self.assertNotIn("verify-label", resumed.next_actions()["verification_tickets"])
        self.assertEqual(["effort", "prompt"], calls)
        for original, evidence, expected in (
            (request["stdout"], outcome.get("recovered_stdout"), b"effort output\nprompt output\n"),
            (request["stderr"], outcome.get("recovered_stderr"), b"prompt failed\n"),
        ):
            if capture == "returned":
                self.assertIsNone(evidence)
            else:
                self.assertIsNotNone(evidence)
                self.assertNotEqual(original, evidence)
            self.assertEqual(expected, (f.root / original).read_bytes())
            for name in (original, evidence or original):
                self.assertEqual(
                    expected,
                    resumed.history.stored_evidence(
                        f.root, address.run_id, name, allow_loose=False
                    ),
                )

    def test_acknowledged_answer_releases_original_dependent_once(self) -> None:
        for loss in ("before-receipt", "after-receipt"):
            with self.subTest(loss=loss):
                self._reconcile_interrupted_answer(lost_before_receipt=loss == "before-receipt")

    def _reconcile_interrupted_answer(self, *, lost_before_receipt: bool) -> None:
        from factory.runtime.implement_runtime import (
            AttemptAddress,
            CessationObservation,
            NonDeliveryEvidence,
            acknowledge_pilot_answer,
            drive_pilot_attempt,
            issue_pilot_answer,
            open_pilot_question,
            reconcile_pilot_nondelivery,
            record_pilot_answer,
        )
        from factory.runtime.implement_runtime import (
            _reconcile_pilot_attempt as reconcile_pilot_attempt,
        )

        f = WorkflowFixture(self.addCleanup, programmatic=True)
        f.fake_acp()
        install_connection(f.config, f.root, "zcode")
        checksum = "c" * 64
        f.ledger.init(f.g, f.config, pilot_bundle_sha256=checksum)
        model = f.config["models"]["glm-5-3"]["id"]
        calls: list[list[str]] = []
        received: list[str] = []

        class AnswerObservation:
            def observe(self, question: PilotQuestion) -> NonDeliveryEvidence | None:
                if received:
                    return None
                return NonDeliveryEvidence(
                    question["id"],
                    question["command_id"],
                    question["dispatch_id"],
                    question["epoch"],
                    question["receipt_hash"],
                    "fixture-transport-withheld-output",
                )

        def transport(
            argv: list[str], *, cwd: Path, stdout: IO[str], stderr: IO[str], check: Literal[False]
        ) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            if argv[-2] == "show":
                stdout.write(
                    json.dumps(
                        {"name": argv[-1], "cwd": str(cwd), "acpx": {"current_model_id": model}}
                    )
                )
            if "prompt" in argv:
                dispatch_id = f.ledger.read()["nodes"]["write-label"]["dispatch_id"]
                question = open_pilot_question(f.ledger, "write-label", dispatch_id, "Choose")
                record_pilot_answer(
                    f.ledger,
                    question["id"],
                    "owner-answer",
                    "Continue",
                    False,
                    dispatch_id,
                    question["epoch"],
                )
                self.assertNotIn("verify-label", f.ledger.next_actions()["verification_tickets"])
                issued = issue_pilot_answer(f.ledger, question["id"])
                assert issued is not None
                payload, proof_path = issued
                self.addCleanup(Path(proof_path).unlink, missing_ok=True)
                if lost_before_receipt:
                    resumed = Ledger(f.root)
                    resolved = reconcile_pilot_nondelivery(
                        resumed, question["id"], AnswerObservation()
                    )
                    self.assertTrue(resolved)
                    self.assertFalse(Path(proof_path).exists())
                    replacement = issue_pilot_answer(resumed, question["id"])
                    assert replacement is not None
                    payload, proof_path = replacement
                    self.addCleanup(Path(proof_path).unlink, missing_ok=True)
                received.append(payload["answer"])
                reconnected = Ledger(f.root)
                (cwd / "lib/example.dart").write_text("completed worker effect")
                draft = f.report("write-label")
                del draft["files"]
                with self.assertRaisesRegex(ValueError, "session generation"):
                    f.ledger.prepare_report(
                        "write-label", draft, [], submit=True, expected_generation=1
                    )
                state = f.ledger.read()
                current = state["nodes"]["write-label"]
                operation_key = next(
                    event["operation_key"]
                    for event in reversed(state["events"])
                    if event["event"] == "transport_requested"
                    and event.get("dispatch_id") == current["dispatch_id"]
                    and event.get("operation") == "prompt"
                )
                f.ledger.prepare_report(
                    "write-label",
                    parse_report_draft(draft),
                    [],
                    submit=True,
                    expected_generation=0,
                    expected_handle=current["handle"],
                    expected_operation_key=operation_key,
                )
                self.assertEqual(0, reconnected.read()["nodes"]["verify-label"]["attempt"])
                self.assertNotIn("verify-label", reconnected.next_actions()["verification_tickets"])
                self.assertFalse(
                    reconcile_pilot_nondelivery(reconnected, question["id"], AnswerObservation())
                )
                with self.assertRaisesRegex(Invalid, "Answer delivery requires reconciliation"):
                    issue_pilot_answer(reconnected, question["id"])
                for _ in range(2):
                    acknowledge_pilot_answer(
                        reconnected,
                        "write-label",
                        question["id"],
                        payload["command_id"],
                        dispatch_id,
                        proof_path,
                    )
            return subprocess.CompletedProcess(argv, 0)

        drive_pilot_attempt(f.ledger, "write-label", run=transport)
        control = f.root / "pilot-control"
        control.mkdir()
        atomic_json(
            control / "start.json",
            Binding(
                run_id=f.ledger.read()["run_id"],
                workspace=str(f.root.resolve()),
                config_path=".factory/factory.yaml",
                task=f"factory-pilot:sha256:{checksum}",
                mode="worktree",
                pilot_bundle_sha256=checksum,
            ).model_dump(),
        )

        class StoppedWorker:
            def observe(self, address: AttemptAddress) -> CessationObservation:
                return CessationObservation(address, "effects_stopped", "controlled-stopped")

        with use_environment({**settings(), CONTROL: str(control)}):
            dependent_ticket = None
            dependent_result = None
            for _ in range(2):
                ledger = Ledger(f.root)
                self.assertTrue(reconcile_pilot_attempt(ledger, "write-label", StoppedWorker()))
                drive_pilot_attempt(ledger, "write-label", run=transport)
                tickets = ledger.next_actions()["verification_tickets"]
                self.assertNotIn("verify-label", ledger.next_actions()["assignment_tickets"])
                if dependent_ticket is None:
                    dependent_ticket = tickets["verify-label"]
                    dependent_result = ledger.verify("verify-label", dependent_ticket)
                    self.assertEqual("PASS", dependent_result.get("outcome"))
                else:
                    self.assertNotIn("verify-label", tickets)
                    self.assertEqual(
                        dependent_result, ledger.verify("verify-label", dependent_ticket)
                    )
        state = f.ledger.read()
        original = state["nodes"]["write-label"]
        dependent = state["nodes"]["verify-label"]
        tracked = {("write-label", "finished"), ("verify-label", "verification_started")}
        effects = [
            (event["event"], event.get("dispatch_id"))
            for event in state["events"]
            if (event.get("node"), event["event"]) in tracked
        ]
        deliveries = [
            event.get("request_id")
            for event in state["events"]
            if event["event"] == "pilot_answer_delivery_requested"
        ]
        acknowledgements = [
            event.get("request_id")
            for event in state["events"]
            if event["event"] == "pilot_answer_accepted"
        ]
        self.assertEqual(["Continue"], received)
        self.assertEqual(["owner-answer"] * (2 if lost_before_receipt else 1), deliveries)
        self.assertEqual(["owner-answer"], acknowledgements)
        self.assertEqual(1, sum("prompt" in call for call in calls))
        self.assertEqual("done", original["status"])
        self.assertEqual(1, dependent["attempt"])
        self.assertEqual(
            [("finished", original["dispatch_id"]), ("verification_started", dependent_ticket)],
            effects,
        )

    def test_stopped_pilot_does_not_apply_submitted_worker_report(self) -> None:
        self._pilot_report_reconciliation(stopping=True)

    def test_unreturned_pilot_prompt_requires_bound_report_and_cessation(self) -> None:
        for trusted_report, stopping in ((True, False), (False, False), (True, True)):
            with self.subTest(trusted_report=trusted_report, stopping=stopping):
                self._pilot_report_reconciliation(stopping=stopping, trusted_report=trusted_report)

    def _pilot_report_reconciliation(
        self, *, stopping: bool, trusted_report: bool | None = None
    ) -> None:
        from factory.runtime.implement_runtime import (
            AttemptAddress,
            CessationObservation,
            PilotPromptAwaitingCessation,
            _attempt_address,
            drive_pilot_attempt,
            pilot_prompt_report_ready,
        )
        from factory.runtime.implement_runtime import (
            _reconcile_pilot_attempt as reconcile_pilot_attempt,
        )

        f = WorkflowFixture(self.addCleanup, programmatic=True)
        f.fake_acp()
        install_connection(f.config, f.root, "zcode")
        checksum = "c" * 64
        f.ledger.init(f.g, f.config, pilot_bundle_sha256=checksum)
        calls: list[list[str]] = []
        model = f.config["models"]["glm-5-3"]["id"]

        def transport(
            argv: list[str], *, cwd: Path, stdout: IO[str], stderr: IO[str], check: Literal[False]
        ) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            if argv[-2] == "show":
                stdout.write(
                    json.dumps(
                        {"name": argv[-1], "cwd": str(cwd), "acpx": {"current_model_id": model}}
                    )
                )
            if "prompt" in argv:
                (cwd / "lib/example.dart").write_text("completed worker effect")
                draft = f.report("write-label")
                del draft["files"]
                address = _attempt_address(f.ledger, "write-label")
                if trusted_report:
                    f.ledger.prepare_report(
                        "write-label",
                        parse_report_draft(draft),
                        [],
                        submit=True,
                        expected_generation=address.generation,
                        expected_handle=address.handle,
                        expected_operation_key=address.operation_key,
                    )
                else:
                    f.ledger.prepare_report(
                        "write-label", parse_report_draft(draft), [], submit=True
                    )
                self.assertEqual(bool(trusted_report), pilot_prompt_report_ready(f.ledger, address))
                if trusted_report is not None:
                    raise PilotPromptAwaitingCessation
            return subprocess.CompletedProcess(argv, 0)

        if trusted_report is None:
            drive_pilot_attempt(f.ledger, "write-label", run=transport)
        else:
            with self.assertRaises(PilotPromptAwaitingCessation):
                drive_pilot_attempt(f.ledger, "write-label", run=transport)
            self.assertNotIn("verify-label", f.ledger.next_actions()["verification_tickets"])
        self.assertEqual("unknown", f.ledger.read()["nodes"]["write-label"]["status"])
        control = f.root / "pilot-control"
        control.mkdir()
        atomic_json(
            control / "start.json",
            Binding.model_validate(
                {
                    "run_id": f.ledger.read()["run_id"],
                    "workspace": str(f.root.resolve()),
                    "config_path": ".factory/factory.yaml",
                    "task": f"factory-pilot:sha256:{checksum}",
                    "mode": "worktree",
                    "pilot_bundle_sha256": checksum,
                }
            ).model_dump(),
        )

        class StoppedWorker:
            def observe(self, address: AttemptAddress) -> CessationObservation:
                return CessationObservation(address, "effects_stopped", "controlled-stopped")

        if stopping:
            self.assertIsNone(receiver_lifecycle.stop(control, "owner requested stop").result)
        observer = StoppedWorker()
        with (
            use_environment({**settings(), CONTROL: str(control)}),
            patch(
                "factory.runtime.implement_runtime.AcpxCessationObserver",
                return_value=observer,
            ) as seal,
        ):
            resumed = Ledger(f.root)
            for _ in range(2):
                self.assertTrue(
                    reconcile_pilot_attempt(resumed, "write-label", observer, seal_report=True)
                )
                drive_pilot_attempt(resumed, "write-label", run=transport)
            if trusted_report and not stopping:
                seal.assert_called_once_with(stop=True)
            else:
                seal.assert_not_called()
        self.assertEqual(1, sum("prompt" in call for call in calls))
        if trusted_report is not None:
            self.assertFalse(
                any(
                    event["event"] == "transport_returned" and event.get("operation") == "prompt"
                    for event in f.ledger.read()["events"]
                )
            )
        if stopping:
            attempt = f.ledger.read()["nodes"]["write-label"]
            self.assertIn("submission", attempt)
            self.assertEqual("blocked", attempt["status"])
            self.assertIsNotNone(receiver_lifecycle.stop(control, "owner requested stop").result)
            return
        if trusted_report is False:
            self.assertEqual("blocked", f.ledger.read()["nodes"]["write-label"]["status"])
            self.assertNotIn("verify-label", f.ledger.next_actions()["verification_tickets"])
            return
        self.assertEqual("done", f.ledger.read()["nodes"]["write-label"]["status"])
        self.assertIn("verify-label", f.ledger.next_actions()["verification_tickets"])

    def test_pilot_worktree_preflight_checks_pinned_connection_without_unqualified_setup(
        self,
    ) -> None:
        f = WorkflowFixture(self.addCleanup, programmatic=True)
        f.fake_acp()
        checksum = "d" * 64
        f.config["implement"] = {"pilot_bundle_sha256": checksum}
        with (
            chdir(f.root),
            patch.object(receiver_prepare, "load_config", return_value=f.config),
            patch.object(receiver_prepare, "_prepare_factory_checks") as prepare,
            patch.object(receiver_prepare, "final_review_settings", return_value=None),
            patch("factory.isolated_runs.receiver_prepare.shutil.which", return_value=None) as find,
            patch(
                "factory.isolated_runs.receiver_prepare.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ) as command,
            patch("factory.adapters.acpx_adapter.install_connection") as setup,
        ):
            with self.assertRaisesRegex(ValueError, "no qualified command boundary"):
                receiver_prepare.preflight(Path(f.config["_path"]), None, prepare_worktree=True)
            prepare.assert_not_called()
            with self.assertRaisesRegex(ValueError, "Missing ACP connection executable"):
                receiver_prepare.preflight(Path(f.config["_path"]), None)
            find.return_value = sys.executable
            receiver_prepare.preflight(Path(f.config["_path"]), None)
        command.assert_not_called()
        setup.assert_not_called()
        self.assertIn(unittest.mock.call(sys.executable), find.call_args_list)

    def test_managed_engine_check_replays_its_exact_receipt(self) -> None:
        f = WorkflowFixture(self.addCleanup, programmatic=True)
        f.ledger.init(f.g, f.config, pilot_bundle_sha256="c" * 64)
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        node = "verify-label"
        dispatch_id = f.ledger.next_actions()["verification_tickets"][node]
        with self.assertRaisesRegex(Invalid, "stale verification ticket"):
            f.ledger.verify(node, "0" * 32)
        self.assertFalse(f.ledger.read().get("executions"))
        first = f.ledger.verify(node, dispatch_id)
        resumed = Ledger(f.root)
        self.assertEqual(first, resumed.verify(node, dispatch_id))
        self.assertEqual("PASS", first.get("outcome"))
        self.assertEqual(1, len(resumed.read()["executions"]))
        self.assertNotIn("assignment", resumed.read()["nodes"][node])

    def test_managed_worktree_verifier_repair_and_archive_survive_restart(self) -> None:
        self._managed_worktree_verifier_repair(change_candidate=True)

    def test_managed_worktree_holds_same_failure_after_one_correction(self) -> None:
        self._managed_worktree_verifier_repair(change_candidate=False)

    def _managed_worktree_verifier_repair(self, *, change_candidate: bool) -> None:
        from factory.runtime.implement_runtime import drive_managed_worktree_graph

        f = WorkflowFixture(self.addCleanup, programmatic=True)
        f.enable_verifier()
        f.config["implement"] = {"review_launch": "disabled"}
        f.config["profiles"]["implementer"]["escalation"] = {
            "to": "human",
            "after_failed_attempts": 3,
        }
        (f.root / ".gitignore").write_text(".factory/\n", encoding="utf-8")

        def git(*args: str) -> str:
            return subprocess.run(
                ["git", *args], cwd=f.root, check=True, capture_output=True, text=True
            ).stdout.strip()

        git("init")
        git("add", ".")
        git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.com",
            "commit",
            "-m",
            "Base",
        )
        base = git("rev-parse", "HEAD")
        checksum = "c" * 64
        run_id = f.ledger.init(f.g, f.config, pilot_bundle_sha256=checksum)["run_id"]
        control = Path(self.enterContext(tempfile.TemporaryDirectory()))
        atomic_json(
            control / "start.json",
            Binding(
                run_id=run_id,
                workspace=str(f.ledger.root),
                mode="worktree",
                config_path=".factory/factory.yaml",
                task="factory-pilot:sha256:" + checksum,
                pilot_bundle_sha256=checksum,
                base_sha=base,
                terminal_authority=TerminalAuthority(
                    request_sha256=checksum, accept_local_commit=True
                ),
                worker_scope=WorkerScope(
                    address=RunAddress(factory_id="fixture", run_id=run_id),
                    resource_id=str(f.ledger.root),
                    start_attempt_id="a" * 32,
                ),
            ).model_dump(mode="json"),
        )
        lost_runtime = False
        before_archive = False
        receipts: list[str] = []
        tickets: list[str] = []
        finalized: list[str] = []

        def drive(node_id: str) -> None:
            nonlocal lost_runtime
            current = f.ledger.read()["nodes"][node_id]
            if current["status"] != "pending":
                return
            f.start(node_id)
            state = f.ledger.read()
            node = next(item for item in state["graph"]["nodes"] if item["id"] == node_id)
            attempt = state["nodes"][node_id]["attempt"]
            if node_id == "write-label":
                (f.root / "lib/example.dart").write_text(
                    "Corrected label" if attempt > 1 and change_candidate else "Draft label",
                    encoding="utf-8",
                )
                f.ledger.finish(node_id, f.report(node_id))
            else:
                verification = state["nodes"]["verify-label"]
                result = verification["engine_verification"]
                self.assertEqual("PASS", result["outcome"])
                if tickets:
                    self.assertNotEqual(tickets[0], verification["dispatch_id"])
                    with self.assertRaisesRegex(Invalid, "Verification is not ready"):
                        f.ledger.verify("verify-label", tickets[0])
                tickets.append(verification["dispatch_id"])
                receipts.append(result["receipts"]["behavior"])
                requirements = verifier.verifier_requirements(state, node)
                defective = attempt == 1 or not change_candidate
                report = f.report(
                    node_id,
                    "FAIL" if defective else "PASS",
                    stage_result="FAIL_CODE" if defective else "VERIFIED",
                    verifier_assessments={
                        key: {
                            "source": item["source"],
                            "status": "defect" if defective else "confirmed",
                            "observation": "Independent inspection of the current label",
                            "evidence": [f"check execution {receipts[-1]}"],
                        }
                        for key, item in requirements.items()
                    },
                )
                f.ledger.finish(node_id, report)
                lost_runtime = attempt == 1

        def at_archive() -> None:
            nonlocal before_archive
            before_archive = True

        def finalize() -> None:
            with use_environment({**settings(), CONTROL: str(control)}):
                finalized.append(
                    Ledger(f.root).archive_managed_worktree("Managed Worktree accepted")
                )

        drive_managed_worktree_graph(
            f.ledger, drive, stopped=lambda: lost_runtime, finalize=at_archive
        )
        self.assertTrue(lost_runtime)
        blocked = f.ledger.read()
        self.assertEqual("blocked", blocked["nodes"]["verifier-label"]["status"])
        self.assertEqual("pending", blocked["nodes"]["accept-label"]["status"])
        lost_runtime = False
        restarted = Ledger(f.root)
        drive_managed_worktree_graph(restarted, drive, stopped=lambda: False, finalize=at_archive)
        self.assertEqual(change_candidate, before_archive)
        self.assertEqual([], finalized)
        [correction] = restarted.read()["corrections"]
        self.assertEqual("write-label", correction["node_id"])
        self.assertEqual("retry", correction["decision"])
        self.assertEqual(1, RepairBudget(restarted.read(), "label").used)
        self.assertEqual(2, len(set(receipts)))
        if not change_candidate:
            held = restarted.read()
            self.assertEqual("blocked", held["nodes"]["verifier-label"]["status"])
            self.assertEqual("pending", held["nodes"]["accept-label"]["status"])
            self.assertEqual([], teacher.pending(f.root))
            return
        for _ in range(2):
            drive_managed_worktree_graph(
                Ledger(f.root), drive, stopped=lambda: False, finalize=finalize
            )
        accepted = Ledger(f.root).history.archived_state(f.root, run_id)
        sha = accepted["isolated_accepted_sha"]
        self.assertEqual("Corrected label", git("show", f"{sha}:lib/example.dart"))
        self.assertEqual(base, git("rev-parse", f"{sha}^"))
        self.assertEqual("completed", accepted["status"])
        self.assertEqual(1, len(finalized))
        with use_environment({**settings(), CONTROL: str(control)}):
            self.assertEqual(
                finalized[0],
                Ledger(f.root).archive_managed_worktree("Managed Worktree accepted"),
            )
        self.assertEqual(1, len(teacher.pending(f.root)))


@pytest.mark.level("integration")
class TeacherRecoveryTests(unittest.TestCase):
    def test_recovery_teacher_claim_race_and_stopped_launch(self) -> None:
        f = WorkflowFixture(self.addCleanup, programmatic=True)
        f.init()
        f.complete()
        ledger = f.ledger
        ledger.archive("completed", "Label verified")
        final = ledger.next_actions()["after_archive"]
        self.assertEqual("ready", final["status"])
        event = final["event_id"]

        root = f.root
        barrier = Barrier(2)

        def launch() -> dict[str, object]:
            barrier.wait(timeout=20)
            return deliver(root, event, None, None, None, Ledger(root).jobs)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = [pool.submit(launch) for _ in range(2)]
            grants = [first.result(timeout=20), second.result(timeout=20)]
        self.assertEqual({"spawn", "reconcile"}, {grant["action"] for grant in grants})
        token = str(grants[0]["dispatch_id"])
        self.assertEqual(token, grants[1]["dispatch_id"])
        stopped = deliver(
            root,
            event,
            None,
            None,
            [token, "Host confirmed first launch never started"],
            ledger.jobs,
        )
        replay = deliver(root, event, None, None, None, ledger.jobs)
        self.assertEqual(
            ("reconcile", "stopped", stopped["ticket"]),
            (replay["action"], replay["status"], replay["ticket"]),
        )
        replacement = deliver(root, event, str(replay["ticket"]), None, None, ledger.jobs)
        self.assertEqual("spawn", replacement["action"])
        self.assertNotEqual(token, replacement["dispatch_id"])
        token = str(replacement["dispatch_id"])
        deliver(root, event, None, [token, "fixture-teacher"], None, ledger.jobs)
        current = deliver(root, event, None, None, None, ledger.jobs)
        self.assertEqual(
            ("reconcile", token, "fixture-teacher"),
            (current["action"], current["dispatch_id"], current["handle"]),
        )
        teacher.complete(
            root,
            event,
            reason="Inspected both accepted versions",
            jobs=ledger.jobs,
            dispatch_id=token,
        )
        self.assertEqual("done", ledger.next_actions()["after_archive"]["status"])
