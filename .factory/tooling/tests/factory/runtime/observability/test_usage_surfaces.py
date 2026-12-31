"""One persisted usage receipt through actual local readers and optional export."""

import io
import json
import shutil
import sqlite3
import subprocess
import unittest
from contextlib import closing, redirect_stdout
from functools import partial
from hashlib import sha256
from math import copysign
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from factory.cli import main
from factory.contracts.runs import RunUsage
from factory.database.provider import current_database
from factory.database.sqlite import (
    artifacts,
    graph_documents,
    graph_records,
    graph_state,
    review_db,
    sqlite_export_feed,
    sqlite_process_repository,
    workflow_db,
    workflow_schema,
)
from factory.database.sqlite.isolated_run_registry import Registry
from factory.environment import use_environment
from factory.isolated_runs.binding import CONTROL, Binding
from factory.isolated_runs.contracts import CollectionGrant, Request, Result, Run, WaitSpan
from factory.isolated_runs.history import ClosureInput, accept_result
from factory.isolated_runs.project import git, run_directory
from factory.isolated_runs.scheduler import wait_totals
from factory.processes.improvement_usage import process_usage, receive
from factory.processes.records import Attempt as ProcessAttempt
from factory.processes.records import ProcessRun, ProcessState, command_identity
from factory.processes.retro_sources import workflow_material
from factory.project.profile_io import fingerprint
from factory.review.check_receipts import stage_execution_id
from factory.review.command_execution import _directory, attempt_identity, capture_command_evidence
from factory.review.command_plan import resolve_command
from factory.review.protocol.contracts import wire_identity
from factory.review.report_versions import ReviewRequest, origin_identity, versioned_report
from factory.runtime.contracts import LedgerEvent
from factory.runtime.observability import export_policy
from factory.runtime.observability.acpx_usage import (
    ArchiveUsage,
    Attempt,
    Cost,
    ManagedUsageReceipt,
    Session,
)
from factory.runtime.observability.epic_usage import calculate, single_run
from factory.runtime.observability.export_feed import RunEvent, RunObservation, TraceCursor
from factory.runtime.observability.observations import ident
from factory.runtime.observability.otlp_bridge import Receiver, SinkError, drain
from factory.runtime.observability.otlp_projection import project
from factory.runtime.observability.projection import token_usage
from factory.runtime.observability.timeline import timeline as read_timeline
from factory.runtime.observability.usage import Charge, Measurement, NativeObservation, Usage
from factory.runtime.scheduling import lifecycle_graph
from factory.runtime.workflow_config import load_config
from factory.runtime.workflow_core import Invalid, atomic_json, digest, graph_identity
from tests import CLI
from tests.factory.runtime.test_project_store import local_closure_fixture
from tests.factory.runtime.workflow_fixture import WorkflowFixture
from tests.fixture_bundle import ROOT

PRIVATE = "SYNTHETIC-PRIVATE-SENTINEL"


@pytest.mark.level("integration")
class UsageSurfacesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.f = WorkflowFixture(self.addCleanup)
        self.root = self.f.root
        git(self.root, "init")
        settings = self.root / ".factory/factory.yaml"
        settings.parent.mkdir()
        settings.write_text("project: project.yaml\n")
        settings.with_name("project.yaml").write_text("id: unit-fixture\n")

    def read_usage(self, run: str) -> dict[str, object]:
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["runs", "--workspace", str(self.root), "usage", run, "--json"])
        reply = json.loads(output.getvalue())
        self.assertEqual(code, 0, reply)
        return dict(reply["result"])

    def test_absent_evidence_retains_unknown_and_rejects_foreign_project(self) -> None:
        run = self.f.init()["run_id"]
        local = self.read_usage(run)
        self.assertEqual(
            local["token_usage"],
            {
                "tokens": None,
                "unallocated_tokens": None,
                "measured_receipts": 0,
                "observed_receipts": 0,
                "measured_attempts": 0,
                "eligible_attempts": 0,
                "shared_sessions": 0,
            },
        )
        self.assertIsNone(local["model_responses"])
        db = self.root / workflow_db.DATABASE
        unsigned = db.read_bytes()
        (self.root / ".factory/project.yaml").write_text(f"id: {PRIVATE.lower()}\n")
        for args in (
            ["runs", "usage", run],
            ["retro", "show", "--run", run],
            ["telemetry", "show", "--run", run],
        ):
            output = io.StringIO()
            with redirect_stdout(output):
                code = main([args[0], "--workspace", str(self.root), *args[1:], "--json"])
            self.assertEqual(code, 1, output.getvalue())
            self.assertNotIn(PRIVATE.lower(), output.getvalue())
            self.assertNotIn(str(self.root), output.getvalue())
        self.assertEqual(db.read_bytes(), unsigned)

    def archive(self) -> tuple[str, str, str]:
        run = self.f.init()["run_id"]
        self.f.start("write-label", "shared")
        first = self.f.ledger.read()["nodes"]["write-label"]["dispatch_id"]
        self.f.ledger.finish("write-label", self.f.report("write-label", "FAIL", summary=PRIVATE))
        self.f.ledger.retry("write-label", "tests", "retry", "author stopped")
        self.f.start("write-label", "shared")
        second = self.f.ledger.read()["nodes"]["write-label"]["dispatch_id"]
        self.f.ledger.finish("write-label", self.f.report("write-label", "FAIL"))

        a, b = (
            Attempt(
                node_id="write-label",
                dispatch_id=dispatch,
                agent="author",
                role="implementer",
                transport="acp",
            )
            for dispatch in (first, second)
        )
        observed = Session(
            name="alias",
            cwd=f"/synthetic/{PRIVATE}",
            connection="opencode",
            attempts=[a, b],
            usage_basis="opencode-acp-usage-v1",
            collection="ok",
            cumulative_cost=Cost(amount=0, currency=""),
            request_token_usage={
                "receipt-one": Usage(
                    input_tokens=300,
                    cache_read_input_tokens=700,
                    output_tokens=200,
                    total_tokens=1200,
                )
            },
        )
        partial = Session(
            name="undocumented",
            cwd=f"/synthetic/{PRIVATE}",
            connection="unknown-layout",
            attempts=[b],
            collection="unavailable",
            cumulative_cost=Cost(amount=0, currency="USD"),
            request_token_usage={"receipt-two": Usage(total_tokens=300)},
        )
        archive = ArchiveUsage(run_id=run, project_id="unit-fixture", sessions=[observed, partial])
        with patch("factory.runtime.workflow.telemetry.collect", return_value=archive.model_dump()):
            self.f.ledger.archive("cancelled", PRIVATE)
        self.f.ledger.clean()
        return run, first, second

    def test_variant_runs_reopen_with_distinct_usage_under_the_same_local_node_ids(self) -> None:
        self.f.require_fixture_review()
        path = self.f.config_file(lambda _: None)
        child = path.parent / "graphs/implement-recovery.yaml"
        original = child.read_text()
        variant = original.replace(
            "stopped, priority: 50, target: wait_owner", "stopped, priority: 50, target: repair"
        ).replace(
            "terminal_worker, priority: 20, target: repair",
            "terminal_worker, priority: 20, target: wait_owner",
        )
        self.assertNotEqual(original, variant)

        def capture(edition: str, counts: tuple[int, int]) -> tuple[str, set[str], str]:
            child.write_text(edition)
            self.f.config = load_config(path)
            state = self.f.init()
            self.assertEqual(state["definitions"]["implement-recovery"], edition)
            run = state["run_id"]
            self.f.start("write-label")
            self.f.ledger.finish("write-label", self.f.report("write-label"))
            self.assertEqual(self.f.verify()["outcome"], "PASS")
            self.f.start("review-label")
            self.f.ledger.finish(
                "review-label", self.f.report("review-label", verdict="APPROVE", findings=[])
            )
            self.f.ledger.accept("accept-label")
            state = self.f.ledger.read()
            sessions = []
            for (node, role), count in zip(
                (("write-label", "implementer"), ("review-label", "reviewer")), counts, strict=True
            ):
                dispatch = state["nodes"][node]["dispatch_id"]
                session = Session(
                    name=run + role,
                    cwd=str(self.root),
                    connection="fixture",
                    usage_basis="opencode-acp-usage-v1",
                    collection="ok",
                    attempts=[
                        Attempt(
                            node_id=node,
                            dispatch_id=dispatch,
                            agent=role,
                            role=role,
                            transport="acp",
                        )
                    ],
                    request_token_usage={
                        "same-local-response": Usage(
                            input_tokens=count - 10, output_tokens=10, total_tokens=count
                        )
                    },
                )
                sessions.append(session)
            archived = ArchiveUsage(run_id=run, project_id="unit-fixture", sessions=sessions)
            with patch(
                "factory.runtime.workflow.telemetry.collect", return_value=archived.model_dump()
            ):
                self.f.ledger.archive("cancelled", "Fixture variant archived")
            self.f.ledger.clean()
            return (
                run,
                {a.dispatch_id for s in sessions for a in s.attempts},
                state["nodes"]["verify-label"]["dispatch_id"],
            )

        first, first_attempts, first_check = capture(variant, (100, 50))
        second, second_attempts, second_check = capture(original, (220, 80))
        self.assertTrue(first_attempts.isdisjoint(second_attempts))
        originals = (first, second)
        parent_attempt = ProcessAttempt(
            role="retro", node="retro", dispatch="parent", number=1, handle="parent"
        )
        receive(
            parent_attempt,
            [Measurement(session="parent", request="same-local-response", tokens=25)],
        )
        parent = ProcessRun(
            run_id="self-improvement-fixture",
            process="self-improvement",
            revision=0,
            subject={"project": "unit-fixture"},
            definitions={},
            handlers={},
            state=ProcessState(
                phase="review",
                attempts={"retro": [parent_attempt]},
                facts={"child": {"run_id": first}},
            ),
        )
        sqlite_process_repository.create(self.root, parent)
        persisted = sqlite_process_repository.get(self.root, parent.run_id)
        self.assertEqual(process_usage(persisted)["tokens"], 25)
        epic = RunUsage.model_validate_json(json.dumps(self.read_usage(parent.run_id)))
        self.assertEqual(epic.token_usage.tokens, 175)
        self.assertEqual(set(epic.outcomes), {parent.run_id, first})
        epic_timeline = read_timeline(
            self.root, parent.run_id, reader=sqlite_export_feed, expected_project="unit-fixture"
        )
        self.assertEqual(
            {s.attributes.get("factory.run.id") for s in epic_timeline}, {parent.run_id, first}
        )
        for _ in range(2):
            for run, attempts, check, total in zip(
                originals,
                (first_attempts, second_attempts),
                (first_check, second_check),
                (150, 300),
                strict=True,
            ):
                usage = RunUsage.model_validate_json(json.dumps(self.read_usage(run)))
                self.assertEqual(usage.token_usage.tokens, total)
                self.assertEqual({a.id for a in usage.attempts}, attempts | {check})
                self.assertEqual(usage.token_usage.measured_attempts, 2)
                spans = read_timeline(
                    self.root, run, reader=sqlite_export_feed, expected_project="unit-fixture"
                )
                by_id = {s.span_id: s for s in spans}
                details = [s for s in spans if s.name == "factory.acpx.request.usage"]
                self.assertEqual(len(details), 2)
                self.assertEqual(
                    {
                        by_id[s.parent_span_id or ""].attributes["factory.dispatch.id"]
                        for s in details
                    },
                    attempts,
                )
        sink = Receiver("http://127.0.0.1:4318/v1/traces", {})
        self.assertEqual(sqlite_export_feed.checkpoint(self.root, "variant")[1], 0)
        for run, total in zip(originals, (150, 300), strict=True):
            with patch.object(Receiver, "_post", return_value=0) as sent:
                for _ in range(2):
                    [record] = [
                        r
                        for r in sqlite_export_feed.read_run(
                            self.root, run, expected_project="unit-fixture"
                        )
                        if isinstance(r, RunObservation)
                    ]
                    sink.send(tuple(project(record)))
            payload, replay = [call.args[0] for call in sent.call_args_list]
            self.assertEqual(payload, replay)
            [resource] = ExportTraceServiceRequest.FromString(payload).resource_spans
            [scope] = resource.scope_spans
            [summary] = [s for s in scope.spans if s.name == "factory.run.usage"]
            fields = {a.key: a.value for a in summary.attributes}
            self.assertEqual(fields["factory.run.id"].string_value, run)
            self.assertEqual(fields["factory.usage.tokens"].int_value, total)

    def test_linked_review_commands_are_counted_once_without_inventing_timing(self) -> None:
        self.assert_linked_review_commands(digest_matches=True)

    def test_missing_linked_review_publication_keeps_command_coverage_unknown(self) -> None:
        self.assert_linked_review_commands(digest_matches=False)

    def assert_linked_review_commands(self, *, digest_matches: bool) -> None:
        run = "run-0ac000000004"
        config = self.f.config_file(lambda _: None)
        method = self.root / ".factory" / "fixture-method"
        shutil.move(config.parent, method)
        self.f.config = load_config(method / config.name)
        request = Request(key="fixture", task="fixture")
        definition = (ROOT / "graphs/isolated-run.yaml").read_text()
        grant = CollectionGrant(allowed=False, policy_sha256="a" * 64)
        result = Result(outcome="cancelled", reason="fixture ended")
        owner = Run(
            id=run,
            request=request,
            definition=definition,
            definition_sha256=digest(definition.encode()),
            config_path=".factory/fixture-method/factory.yaml",
            mode="worktree",
            stage="archive",
            created_at=1,
            prepared_at=2,
            reserved=True,
            profile_id="unit-fixture",
            collection=grant,
            journal=workflow_db.DATABASE,
            resource_id=str(self.root),
            result=result,
            waits=(
                WaitSpan(reason="worker_pool", began_at=3.0, ended_at=8.0),
                WaitSpan(reason="worker_pool", began_at=6.0, ended_at=11.0),
                WaitSpan(reason="worker_pool", began_at=12.0),
                WaitSpan(reason="connectivity", began_at=17.0),
                WaitSpan(reason="owner", began_at=24.0, ended_at=24.0),
            ),
        )
        Registry(self.root).submit(request, owner.config_path, lambda: owner)
        binding_dir = run_directory(self.root, run) / "source"
        binding_dir.mkdir(parents=True)
        atomic_json(
            binding_dir / "start.json",
            Binding(
                run_id=run,
                workspace=str(self.root),
                config_path=self.f.config["_path"],
                task="fixture",
                mode="worktree",
                collection=grant,
                profile_id=owner.profile_id,
            ).model_dump(mode="json"),
        )
        with (
            use_environment({CONTROL: str(binding_dir)}),
            patch("factory.runtime.workflow.managed_worker_admission", return_value=False),
        ):
            self.assertEqual(self.f.init()["run_id"], run)
            self.f.complete()
        review = "code-review-" + "a" * 28
        project_policy = {"sha256": "a" * 64}
        rules_policy = {"grouping": {"max_files": 4}}
        policy_id = fingerprint(rules_policy)
        report = {"snapshot_id": "d" * 64, "rules_policy_id": policy_id}
        spec = {"argv": ["fixture-check"], "cwd": ".", "timeout_seconds": 20}
        ordinary = {"id": "final", "kind": "static", "execution": spec}
        followup = {"id": "followup", "kind": "static", "execution": spec}
        late = {"id": "late", "kind": "static", "execution": spec}
        manifest = {
            "schema_version": "5",
            "review_id": review,
            "mode": "local",
            "base_sha": None,
            "head_sha": "a" * 40,
            "scope_hash": "c" * 64,
            "snapshot_id": report["snapshot_id"],
            "scope_files": [],
            "project_policy": project_policy,
            "checks": [ordinary, late],
            "followup_checks": [followup],
        }
        child = ProcessRun(
            run_id=review,
            process="code-review",
            subject={
                "manifest": manifest,
                "workspace": str(self.root.resolve()),
                "rules_policy": {**rules_policy, "id": policy_id},
            },
            definitions={"code-review": "version: original"},
            handlers={"review.py": "original"},
            state=ProcessState(phase="command"),
            revision=0,
        )
        sqlite_process_repository.create(self.root, child)
        sqlite_process_repository.create(
            self.root, child.model_copy(update={"run_id": "code-review-" + "f" * 28})
        )

        def record_command(tool: str, request_key: str, *, question: bool = False) -> str:
            active = sqlite_process_repository.get(self.root, review)
            current_manifest = manifest
            reserved: dict[str, Any]
            if question:
                current_manifest = {**manifest, "followup_test": {tool: "fixture.case"}}
                active.state.facts["cycle_questions"] = {
                    "question": {
                        "question": {
                            "test_subject": {"test": "fixture.case", "followup_check_id": tool}
                        }
                    }
                }
                original = {"request": request_key, "check": tool, "owner": "fixture"}
                active.state.facts["followup_executing"] = {"question": original}
                reserved = original
                reserve_event = "reserve-followup"
                reserve_request = "internal:" + request_key
                inputs = {"question": "question", "check": tool}
            else:
                check = {"request": request_key, "attempt": 1}
                active.state.facts["executing"] = {tool: check}
                reserved = {**check, "owner": "fixture"}
                reserve_event = "reserve-check"
                reserve_request = request_key
                inputs = {"check": tool}
            sqlite_process_repository.save(
                self.root,
                active,
                reserve_request,
                command_identity(reserve_event, inputs),
                reserve_event,
                reserved,
            )
            active = sqlite_process_repository.get(self.root, review)
            attempt = attempt_identity(manifest, tool, request_key)
            stage_id = stage_execution_id(attempt, tool)
            directory = _directory(self.root, manifest, attempt) / stage_id
            directory.mkdir(parents=True)
            logs = {}
            paths = {}
            for stream in ("stdout", "stderr"):
                path = directory / (stream + ".log")
                path.write_text(PRIVATE)
                paths[stream + "_path"] = str(path)
                logs[stream + "_path"] = digest(path.read_bytes())
            receipt = {
                **wire_identity(manifest),
                "tool_id": tool,
                "status": "PASS",
                "attempt_id": attempt,
                "plan_hash": resolve_command(current_manifest, tool).digest,
                "input_hash": "e" * 64,
                "stages": [
                    {
                        "id": tool,
                        "execution_id": stage_id,
                        "status": "PASS",
                        "launched": True,
                        **({"timing": {"start": 10.0, "end": 12.5}} if question else {}),
                        "command_index": 0,
                        "reason": None,
                        "selection": None,
                        "observations": [],
                        "log_hashes": logs,
                    }
                ],
                "commands": [
                    {
                        **spec,
                        **paths,
                        "exit_code": 0,
                        "stdout_truncated": False,
                        "stderr_truncated": False,
                        "stdout_excerpt": PRIVATE,
                        "stderr_excerpt": PRIVATE,
                    }
                ],
            }
            atomic_json(
                directory.parent / "journal.json",
                {**receipt, "pending": None, "result": receipt},
            )
            if question:
                del active.state.facts["followup_executing"]
                active.state.facts["followup_receipts"] = {"question": receipt}
            else:
                del active.state.facts["executing"]
                active.state.facts.setdefault("checks", {})[tool] = [receipt]
            event = "followup-check" if question else "check"
            request_id = (
                "internal:" + request_key + ":result"
                if question
                else "internal:review-check:" + graph_identity(request_key)
            )
            sqlite_process_repository.save(
                self.root, active, request_id, command_identity(event, inputs), event, receipt
            )
            return stage_id

        execution = record_command("final", "original")
        followup_execution = record_command("followup", "followup:original", question=True)
        current = sqlite_process_repository.get(self.root, review)
        pending = {"owner": "other-worker", "request": "followup:pending", "check": "followup"}
        current.state.facts["followup_executing"] = {"pending": pending}
        sqlite_process_repository.save(
            self.root,
            current,
            "internal:followup:pending",
            command_identity("reserve-followup", {"question": "pending", "check": "followup"}),
            "reserve-followup",
            pending,
        )
        current = sqlite_process_repository.get(self.root, review)
        current.state.facts["final"] = [{"result": report}]
        sqlite_process_repository.save(self.root, current, "published", "qa", "qa", report)
        current = sqlite_process_repository.get(self.root, review)
        reference, _ = versioned_report(current)
        sqlite_process_repository.save(
            self.root, current, "same-publication", "read", "observed", {}
        )
        late_execution = record_command("late", "too-late")

        with self.f.ledger.locked():
            state = self.f.ledger.read()
            self.assertFalse(state.get("review_bindings"))
            state["final_review"] = {"launch": "manual", "mode": "auto", "base_sha": None}
            selected = reference if digest_matches else {**reference, "sha256": "0" * 64}
            self.f.ledger.save(
                state,
                "review_linked",
                node="write-label",
                handoff=review,
                request_id="manual-link",
                review_snapshot_id=report["snapshot_id"],
                review_origin_id=origin_identity(current),
                review_report=selected,
                sha256=selected["sha256"],
            )
        with use_environment({CONTROL: str(binding_dir)}):
            lifecycle_graph.archive(self.f.ledger, "cancelled", "fixture ended", None)
        journal = workflow_db.database_path(self.root)
        with self.assertRaises(LookupError):
            sqlite_export_feed.read_epic(self.root, run, expected_project="unit-fixture")
        requested = ReviewRequest(
            parent=run,
            workspace=str(self.root.resolve()),
            origin=origin_identity(current),
            snapshot=report["snapshot_id"],
            managed=False,
            reports=(reference,),
            closure=None,
        )

        def prepare() -> ClosureInput:
            return local_closure_fixture(self.root, self.root, journal, owner)

        if not digest_matches:
            with self.assertRaisesRegex(Invalid, "does not match its accepted reference"):
                prepare()
            output = io.StringIO()
            with redirect_stdout(output):
                code = main(["runs", "--workspace", str(self.root), "usage", run, "--json"])
            self.assertEqual(code, 1, output.getvalue())
            self.assertNotIn(PRIVATE, output.getvalue())
            return

        with patch("factory.isolated_runs.history.load_config", return_value=self.f.config):
            accepted = accept_result(self.root, owner, prepare(), None, self.root)
            self.assertEqual(accept_result(self.root, owner, None, None, None), accepted)
        with review_db.database(self.root, write=True) as source:
            source.execute(
                "UPDATE process_transitions SET event='note' WHERE run_id=? AND event='followup-check'",
                (review,),
            )
        rejected = binding_dir / "renamed-followup.sqlite3"
        with self.assertRaisesRegex(Invalid, "follow-up differs from its original transition"):
            review_db.project_cuts(
                review_db.database_path(self.root),
                rejected,
                {review: requested},
                (),
                partial(capture_command_evidence, self.root),
            )
        self.assertFalse(rejected.exists())
        shutil.rmtree(binding_dir)
        workflow_uri = journal.resolve().as_uri()
        review_uri = review_db.database_path(self.root).as_uri()
        with (
            patch(
                "factory.isolated_runs.history._verify_receipt_git",
                side_effect=AssertionError("usage opened retained Git"),
            ),
            patch(
                "factory.isolated_runs.history.ready_result",
                side_effect=AssertionError("usage ran full project result verification"),
            ),
            patch(
                "factory.isolated_runs.history.read_closed_journal",
                side_effect=AssertionError("usage walked all original artifacts"),
            ),
            patch.object(sqlite3, "connect", wraps=sqlite3.connect) as opens,
            patch.object(subprocess, "run", wraps=subprocess.run) as processes,
        ):
            local = self.read_usage(run)
            # Each owner store gets a schema-only preflight and one actual reader.
            self.assertEqual(
                [call.args[0] for call in opens.call_args_list],
                [
                    workflow_uri + "?mode=ro",
                    workflow_uri + "?mode=ro",
                    review_uri + "?mode=ro",
                    review_uri + "?mode=ro",
                ],
            )
            self.assertTrue(all(call.kwargs.get("uri") is True for call in opens.call_args_list))
            git_calls = [
                call.args[0] for call in processes.call_args_list if call.args[0][0] == "git"
            ]
            self.assertEqual(len(git_calls), 2)
            self.assertEqual(
                {op for call in git_calls for op in ("rev-parse", "config") if op in call},
                {"rev-parse", "config"},
            )
        commands = local["commands"]
        timing = local["command_time"]
        assert isinstance(commands, list) and isinstance(timing, dict)
        self.assertEqual(len(commands), 3)
        self.assertIn({"run_id": review, "id": execution}, commands)
        self.assertIn({"run_id": review, "id": followup_execution}, commands)
        self.assertNotIn({"run_id": review, "id": late_execution}, commands)
        self.assertEqual((timing["measured"], timing["eligible"]), (2, 3))
        self.assertGreaterEqual(timing["seconds"], 2.5)
        workers = accepted.waits.worker_intervals_by_dispatch
        self.assertTrue(workers)
        self.assertEqual(
            local["waits"],
            {
                run: {
                    "run": {
                        "worker_pool": {"measured_seconds": 8.0, "incomplete": 1},
                        "connectivity": {"measured_seconds": None, "incomplete": 1},
                        "owner": {"measured_seconds": 0.0, "incomplete": 0},
                    },
                    "workers": {key: wait_totals(spans) for key, spans in workers.items()},
                }
            },
        )
        self.assertEqual(local["gaps"], ["Incomplete linked Code Review command evidence"])
        self.assertIsNone(local["automatic_recoveries"])
        self.assertNotIn(PRIVATE, json.dumps(local))
        retro = io.StringIO()
        with redirect_stdout(retro):
            code = main(["retro", "--workspace", str(self.root), "show", "--run", run, "--json"])
        self.assertEqual(code, 0, retro.getvalue())
        self.assertEqual(json.loads(retro.getvalue())["result"], local)
        spans = read_timeline(
            self.root, run, reader=sqlite_export_feed, expected_project="unit-fixture"
        )
        linked = [s for s in spans if s.attributes.get("factory.review.run.id") == review]
        self.assertEqual(len(linked), 2)
        self.assertEqual(
            {s.span_id for s in linked},
            {
                ident(run, "linked-review-check", review, physical)
                for physical in (execution, followup_execution)
            },
        )
        self.assertTrue(all(s.parent_span_id == ident(run) for s in linked))
        self.assertEqual(
            {s.span_id: (s.start_ns, s.end_ns) for s in linked},
            {
                ident(run, "linked-review-check", review, execution): (None, None),
                ident(run, "linked-review-check", review, followup_execution): (
                    10_000_000_000,
                    12_500_000_000,
                ),
            },
        )
        material = workflow_material(self.root, run, current_database())
        archive = material.facts["isolated_archive"]
        self.assertEqual(archive["review_check_count"], 2)
        self.assertEqual(
            {c["execution"]: (c["at"], c["ended"]) for c in archive["review_checks"]},
            {execution: (None, None), followup_execution: (10.0, 12.5)},
        )
        self.assertNotIn(PRIVATE, json.dumps(archive))
        [observation] = [
            r for r in sqlite_export_feed.read_run(self.root, run) if isinstance(r, RunObservation)
        ]
        exported = list(project(observation))
        self.assertTrue(
            all("factory.review.run.id" not in {a.key for a in s.attributes} for s in exported)
        )

        [cut] = accepted.reviews
        with review_db.database(self.root, write=True) as db:
            kind, payload = db.execute(
                "DELETE FROM graph_documents WHERE id=? RETURNING kind,payload", (cut.cut_id,)
            ).fetchone()
        partial_usage = self.read_usage(run)
        partial_commands, gaps = partial_usage["commands"], partial_usage["gaps"]
        assert isinstance(partial_commands, list) and isinstance(gaps, list)
        self.assertEqual(len(partial_commands), 1)
        self.assertIn("Accepted Code Review command boundary is unavailable", gaps)
        self.assertNotIn(PRIVATE, json.dumps(partial_usage))
        self.assertFalse(
            any(
                s.attributes.get("factory.review.run.id") == review
                for s in read_timeline(self.root, run, reader=sqlite_export_feed)
            )
        )
        with review_db.database(self.root, write=True) as db:
            graph_documents.import_document(db, kind, cut.cut_id, payload)
        self.assertEqual(self.read_usage(run), local)

    def test_archive_cli_retro_and_redelivery_agree(self) -> None:
        self.enterContext(patch.object(export_policy, "enabled", return_value=True))
        run, author, reviewer = self.archive()
        self.assertEqual(
            current_database().history.archived_state(self.root, run)["status"], "cancelled"
        )
        db = self.root / workflow_db.DATABASE
        saved = db.read_bytes()
        record = sqlite_export_feed.read_epic(self.root, run, expected_project="unit-fixture")
        self.assertEqual(calculate(record).token_total, 1200)
        material = workflow_material(self.root, run, current_database())
        self.assertEqual(material.facts["usage"]["tokens"], 1200)
        self.assertEqual(material.facts["usage"]["unattributed_sessions"], 1)

        usage = subprocess.run(
            [*CLI, "runs", "usage", run, "--json"],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=True,
        )
        result = json.loads(usage.stdout)["result"]
        self.assertEqual(result, self.read_usage(run))
        self.assertEqual(result["outcomes"], {run: "cancelled"})
        self.assertEqual(
            result["token_usage"],
            {
                "tokens": 1200,
                "unallocated_tokens": 1200,
                "measured_receipts": 1,
                "observed_receipts": 2,
                "measured_attempts": 0,
                "eligible_attempts": 2,
                "shared_sessions": 1,
            },
        )
        allocation = next(item for item in result["receipts"] if "input_tokens" in item["counters"])
        self.assertEqual({item["id"] for item in allocation["owners"]}, {author, reviewer})
        self.assertEqual(allocation["counters"]["input_tokens"], 1000)
        self.assertEqual(allocation["counters"]["cache_read_input_tokens"], 700)
        self.assertIsNone(allocation["role"])
        charges = [item["charge"] for item in result["receipts"] if item["charge"] is not None]
        self.assertEqual(charges, [{"amount": 0, "currency": "USD"}])
        self.assertEqual(result["tokens_by_outcome"], {"cancelled": 1200})
        self.assertIsNone(result["tariff_estimate"])
        self.assertIsNone(result["parent_wait_model_responses"])
        self.assertEqual(result["attempt_time"]["measured"], 2)
        self.assertNotIn(PRIVATE, usage.stdout)

        text = subprocess.run(
            [*CLI, "runs", "usage", run],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("Tokens: 1200 (1200 unallocated)", text.stdout)
        self.assertIn("Charged: 0 USD; tariff estimate: unavailable", text.stdout)
        retro = io.StringIO()
        with redirect_stdout(retro):
            rc = main(["retro", "--workspace", str(self.root), "show", "--run", run, "--json"])
        self.assertEqual(rc, 0, retro.getvalue())
        self.assertEqual(json.loads(retro.getvalue())["result"], result)
        timeline = io.StringIO()
        with redirect_stdout(timeline):
            rc = main(["telemetry", "show", "--workspace", str(self.root), "--run", run, "--json"])
        self.assertEqual(rc, 0, timeline.getvalue())
        (summary,) = (
            span
            for span in json.loads(timeline.getvalue())["observations"]
            if span["name"] == "factory.run.usage"
        )
        self.assertEqual(summary["attributes"]["factory.usage.tokens"], 1200)
        self.assertEqual(db.read_bytes(), saved)

        sink = Receiver("http://127.0.0.1:4318/v1/traces", {})
        self.enterContext(
            patch.object(
                export_policy,
                "signal_settings",
                return_value={"enabled": True, "endpoint": sink.url},
            )
        )
        with patch("factory.runtime.observability.otlp_bridge.HTTPConnection") as client:
            client.return_value.request.side_effect = ConnectionRefusedError(PRIVATE)
            with self.assertRaisesRegex(SinkError, "^OTLP receiver unavailable$"):
                drain(self.root, sink, "offline-usage")
        self.assertEqual(self.read_usage(run), result)

        save_cursor = sqlite_export_feed.save_cursor

        def lose_ack(root: Path, key: str, cursor: TraceCursor) -> None:
            if cursor.pending_digest is None:
                raise OSError("no ACK")
            save_cursor(root, key, cursor)

        with patch.object(Receiver, "_post", return_value=0) as capture:
            with patch.object(export_policy, "signal_settings", return_value=None):
                self.assertEqual(drain(self.root, sink, "offline-usage"), 0)
                capture.assert_not_called()
            # Lose the local ACK after delivery. The next drain must send the same bytes.
            with patch.object(sqlite_export_feed, "save_cursor", side_effect=lose_ack):
                with self.assertRaisesRegex(OSError, "no ACK"):
                    drain(self.root, sink, "offline-usage", feed=sqlite_export_feed)
            self.assertEqual(drain(self.root, sink, "offline-usage", feed=sqlite_export_feed), 0)
            drain(self.root, sink, "offline-usage", feed=sqlite_export_feed)
        payloads = [invocation.args[0] for invocation in capture.call_args_list]
        self.assertEqual(len(payloads), 2)
        self.assertEqual(payloads[0], payloads[1])
        self.assertNotIn(PRIVATE.encode(), payloads[0])
        envelope = ExportTraceServiceRequest.FromString(payloads[0])
        spans = envelope.resource_spans[0].scope_spans[0].spans
        sessions = [
            {attr.key: attr.value for attr in span.attributes}
            for span in spans
            if span.name == "factory.acpx.session"
        ]
        (valid_charge,) = (attrs for attrs in sessions if "factory.cost.amount" in attrs)
        self.assertEqual(valid_charge["factory.cost.scope"].string_value, "session_cumulative")
        self.assertNotIn("factory.dispatch.id", valid_charge)
        self.assertEqual(
            {
                attrs["factory.acpx.session"].string_value
                for attrs in sessions
                if attrs is not valid_charge
            },
            {"alias", "undocumented"},
        )
        self.assertEqual(valid_charge["factory.cost.amount"].WhichOneof("value"), "double_value")
        self.assertEqual(valid_charge["factory.cost.amount"].double_value, 0)
        self.assertEqual(valid_charge["factory.cost.currency"].string_value, "USD")
        (aggregate,) = (span for span in spans if span.name == "factory.run.usage")
        fields = {attr.key: attr.value for attr in aggregate.attributes}
        self.assertEqual(fields["factory.run.id"].string_value, run)
        self.assertEqual(fields["factory.project.id"].string_value, result["project_id"])
        for key, number in result["token_usage"].items():
            self.assertEqual(fields[f"factory.usage.{key}"].int_value, number)
        self.assertEqual(self.read_usage(run), result)


@pytest.mark.level("integration")
@pytest.mark.parametrize(
    ("repeat", "review", "distinct", "amount", "total", "assigned", "unallocated"),
    [
        (False, False, False, 100, 100, 1, None),
        (True, False, False, 100, 100, 0, 100),
        (False, True, False, 100, 150, 2, None),
        (True, True, False, 100, 150, 1, 100),
        (True, True, True, 100, 250, 3, None),
        (True, True, False, 110, 50, 1, None),
    ],
    ids=("author", "repeat", "review", "repeat-review", "distinct", "conflict"),
)
def test_ac04_same_persisted_usage_calculation_on_local_and_feed_input(
    tmp_path: Path,
    repeat: bool,
    review: bool,
    distinct: bool,
    amount: int,
    total: int,
    assigned: int,
    unallocated: int | None,
) -> None:
    run, project_id = "run", "project"
    events: list[LedgerEvent] = [{"event": "created", "at": 1.0}]
    attempts: list[tuple[str, str, str, int]] = [("a", "implementer", "author", 100)]
    if repeat:
        attempts.append(("b", "implementer", "second" if distinct else "author", amount))
    if review:
        attempts.append(("c", "reviewer", "review", 50))
    sessions = []
    for dispatch, role, thread, tokens in attempts:
        archived_owner = not (role == "reviewer" and repeat and not distinct and amount == 100)
        handle = f"handle-{dispatch}" if archived_owner else "handle-a"
        connection = "other-transport" if dispatch == "b" else "synthetic"
        if role == "implementer" or (review and not repeat):
            events.append(
                {
                    "event": "reserved",
                    "at": float(len(events) + 1),
                    "node": role,
                    "dispatch_id": dispatch,
                }
            )
        receipt = ManagedUsageReceipt(
            collection="ok",
            basis="codex",
            counter_scope="model_response",
            acpSessionId=sha256(thread.encode()).hexdigest(),
            request_token_usage={
                sha256(b"response").hexdigest(): Usage(
                    input_tokens=tokens - 10,
                    output_tokens=10,
                )
            },
        )
        events.append(
            {
                "event": "managed_review_usage" if role == "reviewer" else "pilot_worker_stopped",
                "at": float(len(events) + 1),
                "node": role,
                "dispatch_id": dispatch,
                "role": role,
                "handle": handle,
                "connection": connection,
                "model": "synthetic",
                "effort": "medium",
                "managed_acpx_usage": receipt.model_dump(mode="json"),
            }
        )
        if not archived_owner:
            continue
        sessions.append(
            Session(
                name=handle,
                connection=connection,
                cwd="/fixture",
                collection="ok",
                attempts=[
                    Attempt(
                        node_id=role,
                        dispatch_id=dispatch,
                        role=role,
                        agent=role,
                        transport="acp",
                        managed_usage=receipt,
                    )
                ],
            )
        )
    events.append({"event": "archived", "at": 15.0})

    def read(sessions: list[Session], filename: str) -> tuple[RunObservation, RunObservation]:
        archived = ArchiveUsage(run_id=run, project_id=project_id, sessions=sessions)
        database = tmp_path / filename
        with closing(sqlite3.connect(database)) as db, db:
            db.executescript(workflow_schema.SCHEMA)
            db.execute(
                """INSERT INTO runs(run_id,status,revision,workspace,project_id,current,origin)
                   VALUES (?, 'completed', 1, '/fixture', ?, 0, 'direct')""",
                (run, project_id),
            )
            graph_records.write(db, run, [graph_records.Collection("run", "events", events)])
            artifacts.put(
                db,
                run,
                artifacts.Artifact(
                    f".factory/memory/history/{run}/usage.acpx.json",
                    "usage",
                    archived.model_dump_json().encode(),
                ),
            )
            db.execute(
                """INSERT INTO sealed_artifacts(run_id,path,kind,node_id,dispatch_id,sha256,document_id)
                   SELECT run_id,path,kind,node_id,dispatch_id,sha256,document_id FROM artifacts"""
            )
            db.execute("UPDATE runs SET sha256=?", (graph_state.seal(db, run),))
            scope = sqlite_export_feed._scope(
                Path("/fixture"), db, run, expected_project=project_id
            )
            local = sqlite_export_feed._run(Path("/fixture"), db, run, None, scope, local=True)
        with closing(sqlite3.connect(database)) as db:
            db.execute("BEGIN")
            scope = sqlite_export_feed._scope(tmp_path, db, run, local=False)
            export = sqlite_export_feed._run(tmp_path, db, run, "2026-12-21T00:00:00Z", scope)
        return local, export

    local, export = read(sessions, "first.sqlite")
    measured = calculate(single_run(local))
    assert calculate(single_run(export)) == measured
    if repeat and review and not distinct and amount == 100:
        assert all(a.role != "reviewer" for s in export.sessions for a in s.attempts)
    observed = token_usage(measured)
    assert observed.tokens == total
    assert observed.eligible_attempts == len(attempts)
    assert observed.unallocated_tokens == unallocated
    assert observed.measured_attempts == assigned
    assert ("Conflicting counters for one receipt" in measured.gaps) is (amount == 110)

    sink = Receiver("http://127.0.0.1:4318/v1/traces", {})
    with patch.object(Receiver, "_post", return_value=0) as capture:
        sink.send(tuple(project(export)))
        reversed_export = read(list(reversed(sessions)), "reverse.sqlite")[1]
        sink.send(tuple(project(reversed_export)))
    raw, backwards = [invocation.args[0] for invocation in capture.call_args_list]
    assert raw == backwards
    (resource,) = ExportTraceServiceRequest.FromString(raw).resource_spans
    (scope,) = resource.scope_spans
    assert [(item.key, item.value.string_value) for item in resource.resource.attributes] == [
        ("service.name", "overfactory")
    ]
    assert (scope.scope.name, scope.scope.version) == ("overfactory", "2")
    (root,) = (span for span in scope.spans if span.name == "factory.run")
    (summary,) = (span for span in scope.spans if span.name == "factory.run.usage")
    fields = {item.key: item.value for item in summary.attributes}
    assert fields["factory.usage.tokens"].int_value == total
    assert fields["factory.usage.coverage"].string_value == (
        "partial" if amount == 110 else "complete"
    )
    assert len({span.span_id for span in scope.spans}) == len(scope.spans)
    assert all(span.trace_id == root.trace_id for span in scope.spans)
    ids = {span.span_id for span in scope.spans}
    for span in scope.spans:
        assert span.span_id == root.span_id or span.parent_span_id in ids
        assert all(link.trace_id == root.trace_id and link.span_id in ids for link in span.links)
        if span.name == "factory.attempt":
            assert span.end_time_unix_nano == span.start_time_unix_nano
    bindings = {
        next(
            item.value.string_value for item in span.attributes if item.key == "factory.dispatch.id"
        ): span.span_id
        for span in scope.spans
        if span.name == "factory.acpx.assignment"
    }
    reservations = {
        next(
            item.value.string_value for item in span.attributes if item.key == "factory.dispatch.id"
        ): span.span_id
        for span in scope.spans
        if span.name == "factory.attempt"
    }
    numeric = []
    for detail in (span for span in scope.spans if span.name == "factory.acpx.request.usage"):
        attrs = {item.key: item.value for item in detail.attributes}
        assert detail.end_time_unix_nano == detail.start_time_unix_nano
        if "factory.usage.derived_total_tokens" not in attrs:
            assert amount == 110
            assert "factory.usage.total_tokens" not in attrs
            assert attrs["factory.usage.coverage"].string_value == "partial"
            continue
        value = attrs["factory.usage.derived_total_tokens"].int_value
        numeric.append(value)
        if value == 50:
            assert detail.parent_span_id == reservations.get("c", root.span_id)
            assert [link.span_id for link in detail.links] == [reservations.get("c", bindings["c"])]
            assert ("factory.usage.parent_missing" in attrs) is ("c" not in reservations)
        elif repeat and not distinct:
            assert detail.parent_span_id == root.span_id
            assert {link.span_id for link in detail.links} == {reservations["a"], reservations["b"]}
    assert sum(numeric) == total
    assert len(numeric) == observed.measured_receipts
    for private in (b"/fixture", b"handle-a:response", sha256(b"response").hexdigest().encode()):
        assert private not in raw


@pytest.mark.level("unit")
@pytest.mark.parametrize("reset", [False, True], ids=["growth", "reset"])
def test_otlp_separates_billing_currencies_and_excludes_overlapping_windows(reset: bool) -> None:
    run, project_id = "run", "project"

    def event(kind: str, at: float, dispatch: str | None = None) -> RunEvent:
        return RunEvent(kind, at, dispatch, dispatch, None, None, None, None, None, None, None)

    events = [event("created", 1.0)]
    sessions = []
    for index, (dispatch, currency, amount, billing) in enumerate(
        [
            ("first", "USD", 2, "usd"),
            ("second", "USD", 1 if reset else 3, "usd"),
            ("review", "EUR", 0, "eur"),
        ],
        start=2,
    ):
        events.extend(
            [
                event("reserved", float(index), dispatch),
                event("pilot_worker_stopped", index + 0.5, dispatch),
            ]
        )
        receipt = ManagedUsageReceipt(
            collection="ok",
            basis="codex",
            counter_scope="model_response",
            acpSessionId=sha256(b"private-thread").hexdigest(),
            acpxRecordId=sha256(billing.encode()).hexdigest(),
            request_token_usage={
                sha256(b"private-response").hexdigest(): Usage(
                    input_tokens=80,
                    output_tokens=20,
                    cache_read_input_tokens=10,
                    cache_creation_input_tokens=0,
                    thought_tokens=5,
                )
            },
            cumulative_cost=Cost(amount=amount, currency=currency),
        )
        sessions.append(
            Session(
                name=dispatch,
                cwd="/private/workspace",
                connection="test",
                collection="ok",
                attempts=[
                    Attempt(
                        node_id=dispatch,
                        dispatch_id=dispatch,
                        agent=dispatch,
                        role="implementer",
                        transport="acp",
                        managed_usage=receipt,
                    )
                ],
            )
        )
    events.append(event("archived", 8.0))
    windows = [
        NativeObservation.from_receipt(
            "first",
            "first",
            Measurement(
                session="private-native",
                request=request,
                scope="turn",
                basis="codex",
                previous_usage=Usage(total_tokens=start),
                usage=Usage(total_tokens=stop),
                cost=Charge(amount=1, currency="USD") if request == "private-safe" else None,
            ),
        )
        for request, start, stop in [
            ("private-a", 0, 100),
            ("private-a", 0, 110),
            ("private-b", 100, 130),
            ("private-safe", 130, 180),
        ]
    ]
    record = RunObservation(
        run=run,
        project=project_id,
        status="completed",
        at=None,
        events=events,
        corrections=[],
        current_dispatches=set(),
        applications=[],
        sessions=sessions,
        transports=[],
        checks=[],
        reports={},
        native=windows,
    )
    sink = Receiver("http://127.0.0.1:4318/v1/traces", {})
    with patch.object(Receiver, "_post", return_value=0) as capture:
        sink.send(tuple(project(record)))
        windows.reverse()
        sink.send(tuple(project(record)))
    payload, backwards = [invocation.args[0] for invocation in capture.call_args_list]
    assert payload == backwards
    assert b"private-" not in payload and b"/private/" not in payload
    (resource,) = ExportTraceServiceRequest.FromString(payload).resource_spans
    (scope,) = resource.scope_spans
    (root,) = [span for span in scope.spans if span.name == "factory.run"]
    fields = [(span, {item.key: item.value for item in span.attributes}) for span in scope.spans]
    charges = [
        (
            attrs["factory.cost.scope"].string_value,
            attrs["factory.cost.currency"].string_value,
            attrs["factory.cost.amount"].double_value,
        )
        for _, attrs in fields
        if "factory.cost.amount" in attrs
    ]
    expected = [("session_cumulative", "EUR", 0), ("turn", "USD", 1)]
    if not reset:
        expected.append(("session_cumulative", "USD", 3))
    assert sorted(charges) == sorted(expected)
    (author,) = [attrs for span, attrs in fields if span.name == "factory.acpx.request.usage"]
    assert author["gen_ai.usage.cache_read.input_tokens"].int_value == 10
    assert author["gen_ai.usage.cache_creation.input_tokens"].int_value == 0
    assert author["factory.usage.thought_tokens"].int_value == 5
    assert author["factory.usage.derived_total_tokens"].int_value == 100
    (native,) = [attrs for span, attrs in fields if span.name == "factory.native.usage"]
    assert native["factory.usage.total_tokens"].int_value == 50
    (aggregate,) = [attrs for span, attrs in fields if span.name == "factory.run.usage"]
    assert aggregate["factory.usage.tokens"].int_value == 150
    assert aggregate["factory.usage.coverage"].string_value == "partial"
    for span, attrs in fields:
        if "factory.usage.scope" not in attrs and "factory.cost.amount" in attrs:
            assert span.parent_span_id == root.span_id
            assert "factory.dispatch.id" not in attrs and "factory.usage.total_tokens" not in attrs


@pytest.mark.level("integration")
def test_otlp_normalizes_both_persisted_signs_of_measured_zero_cost(tmp_path: Path) -> None:
    run = "signed-zero"
    starts: list[LedgerEvent] = [
        {"event": "created", "at": 1.0},
        {"event": "reserved", "at": 2.0, "node": "author", "dispatch_id": "first"},
        {"event": "reserved", "at": 3.0, "node": "reviewer", "dispatch_id": "second"},
    ]
    finishes: list[LedgerEvent] = [
        {
            "event": "finished",
            "at": 4.0 + index,
            "node": node,
            "dispatch_id": dispatch,
            "usage": [
                Measurement(
                    session="shared",
                    request="same",
                    tokens=100,
                    cost=Charge(currency="USD", amount=amount),
                ).model_dump(mode="json")
            ],
        }
        for index, (node, dispatch, amount) in enumerate(
            [("author", "first", -0.0), ("reviewer", "second", 0.0)]
        )
    ]
    sink = Receiver("http://127.0.0.1:4318/v1/traces", {})
    payloads = []
    for index, ordered in enumerate((finishes, finishes[::-1])):
        database = tmp_path / f"order-{index}.sqlite"
        with closing(sqlite3.connect(database)) as db, db:
            db.executescript(workflow_schema.SCHEMA)
            db.execute(
                """INSERT INTO runs(run_id,status,revision,workspace,project_id,current,origin)
                   VALUES (?, 'completed', 1, '/fixture', 'project', 0, 'direct')""",
                (run,),
            )
            events = [*starts, *ordered, {"event": "archived", "at": 8.0}]
            graph_records.write(db, run, [graph_records.Collection("run", "events", events)])
            db.execute("UPDATE runs SET sha256=?", (graph_state.seal(db, run),))
        with closing(sqlite3.connect(database)) as db:
            db.execute("BEGIN")
            run_scope = sqlite_export_feed._scope(tmp_path, db, run, local=False)
            record = sqlite_export_feed._run(tmp_path, db, run, "2026-12-21T00:00:00Z", run_scope)
        signs = [
            copysign(1, row.receipt.cost.amount)
            for row in record.for_usage().native
            if row.receipt.cost is not None
        ]
        assert signs == ([-1.0, 1.0] if index == 0 else [1.0, -1.0])
        (line,) = calculate(single_run(record)).lines
        assert line.charge is not None and line.charge.amount == 0
        assert copysign(1, line.charge.amount) == 1
        with patch.object(Receiver, "_post", return_value=0) as capture:
            sink.send(tuple(project(record)))
        payload = capture.call_args.args[0]
        payloads.append(payload)
        (resource,) = ExportTraceServiceRequest.FromString(payload).resource_spans
        (scope,) = resource.scope_spans
        (detail,) = (span for span in scope.spans if span.name == "factory.native.usage")
        fields = {item.key: item.value for item in detail.attributes}
        assert fields["factory.usage.total_tokens"].int_value == 100
        assert fields["factory.cost.currency"].string_value == "USD"
        amount = fields["factory.cost.amount"]
        assert amount.WhichOneof("value") == "double_value"
        assert amount.double_value == 0 and copysign(1, amount.double_value) == 1
    assert payloads[0] == payloads[1]
