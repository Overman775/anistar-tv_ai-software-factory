"""Exercise the shared SQLite admission and persistent request identity."""

import io
import json
import ssl
import tempfile
import time
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from threading import Event
from unittest.mock import create_autospec, patch

import yaml

from factory.cli import main
from factory.database.provider import current_database
from factory.database.sqlite.isolated_run_registry import Registry
from factory.database.sqlite.workflow_db import database
from factory.isolated_runs.binding import Binding, Lease
from factory.isolated_runs.contracts import (
    Answer,
    Base,
    BranchDelivery,
    JournalStatus,
    NodeStatus,
    Question,
    Request,
    Result,
    Run,
    WaitReason,
    WaitSpan,
)
from factory.isolated_runs.diagnostics import _assessment, recover_run
from factory.isolated_runs.environment import Environment
from factory.isolated_runs.history import retro_summary, seal
from factory.isolated_runs.host import ANSWER_LIMIT, TIMEOUT_REASON, Host, answer, serve, wake
from factory.isolated_runs.hosts import HostTarget
from factory.isolated_runs.opensandbox import (
    OpenSandboxAdapter,
    OpenSandboxCreateRejected,
    OpenSandboxCreateUnknown,
    OpenSandboxUnavailable,
    SandboxResource,
)
from factory.isolated_runs.receiver import (
    Observation,
    RoleRoute,
    StartReceipt,
    settled_review_workers,
)
from factory.isolated_runs.scheduler import Reachability, wait_totals
from factory.paths import FACTORY_ROOT
from factory.processes.records import Attempt, ProcessRun, ProcessState
from factory.runtime.transport.streams import ProviderPause
from factory.runtime.workflow_core import Invalid, atomic_json, digest
from tests.factory.runtime.workflow_fixture import WorkflowFixture

BASE = "a" * 40
ACCEPTED = "b" * 40
GRAPH = (FACTORY_ROOT / "graphs" / "isolated-run.yaml").read_text(encoding="utf-8")


class RegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(scratch)
        self.registry = Registry(self.root)

    def request(self, number: int, *, predecessor: str | None = None) -> Run:
        request = Request(key=str(number), task="task", predecessor=predecessor)
        return Run(
            id=f"run-{number:012x}",
            request=request,
            definition=GRAPH,
            definition_sha256=digest(GRAPH.encode("utf-8")),
            config_path=".factory/factory.yaml",
            mode="container" if number % 2 else "worktree",
            stage="queued",
            created_at=float(number),
            base=Base(commit=BASE, branch="main") if predecessor is None else None,
            predecessor=predecessor,
        )

    def submit(self, run: Run) -> Run:
        return self.registry.submit(run.request, run.config_path, lambda: run)

    def remote(self, number: int, target: HostTarget) -> Run:
        run = self.request(number)
        return self.submit(
            run.model_copy(
                update={
                    "request": run.request.model_copy(update={"host": target.name}),
                    "mode": "container",
                    "target": target,
                    "image": "fixture:one",
                }
            )
        )

    def test_remote_cleanup_reconciles_interrupted_delete_before_retrying(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        resource = SandboxResource(id="fixture-1", run_id="run-000000000001", image="fixture:one")
        run = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        cleaning = self.registry.change(
            run.id,
            lambda current: current.model_copy(
                update={
                    "stage": "cleanup",
                    "resource_id": resource.id,
                    "archive_sha256": "a" * 64,
                    "result": Result(outcome="cancelled", reason="fixture stop"),
                }
            ),
        )
        adapter = create_autospec(OpenSandboxAdapter, instance=True)
        adapter.inspect.return_value = resource
        adapter.find.return_value = []
        adapter.remove.side_effect = [OpenSandboxUnavailable("Interrupted DELETE"), None]
        with (
            patch.dict("os.environ", {"FIXTURE_KEY_A": "fixture-only"}),
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=adapter),
            patch("factory.isolated_runs.host.verify"),
        ):
            Host(self.root).tick(cleaning, 0)
            pending = self.registry.get(run.id)
            self.assertTrue(pending.delete_requested)
            self.assertFalse(pending.delete_acknowledged)
            Host(self.root).tick(pending, 0)
            acknowledged = self.registry.get(run.id)
            self.assertTrue(acknowledged.delete_acknowledged)
            Host(self.root).tick(acknowledged, 0)
            adapter.inspect.return_value = None
            Host(self.root).tick(self.registry.get(run.id), 0)
        self.assertEqual(adapter.remove.call_count, 2)
        self.assertEqual(self.registry.get(run.id).stage, "finalize")

    def test_remote_answer_stops_before_publish_if_owner_requests_stop(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        run = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        resource = SandboxResource(id="fixture-1", run_id=run.id, image="fixture:one")
        question = Question(id="question-000000000001", text="Proceed?", opened_at=time.time())
        waiting = self.registry.change(
            run.id,
            lambda current: current.model_copy(
                update={
                    "stage": "waiting",
                    "resource_id": resource.id,
                    "start_confirmed": True,
                    "question": question,
                    "question_at": question.opened_at,
                    "answer": Answer(question=question.id, text="Yes"),
                    "answer_at": question.opened_at,
                }
            ),
        )
        adapter = create_autospec(OpenSandboxAdapter, instance=True)
        adapter.inspect.return_value = resource

        def stop_during_upload(
            _resource: SandboxResource,
            _path: str,
            _data: bytes,
            *,
            checkpoint: Callable[[], None],
        ) -> None:
            checkpoint()
            self.registry.stop(run.id, "fixture stop during answer")
            checkpoint()
            self.fail("A stale answer reached publication")

        adapter.write_file.side_effect = stop_during_upload
        with (
            patch.dict("os.environ", {"FIXTURE_KEY_A": "fixture-only"}),
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=adapter),
        ):
            Host(self.root).tick(waiting, 0)
        adapter.write_file.assert_called_once()
        self.assertEqual(self.registry.get(run.id).stop_reason, "fixture stop during answer")

    def test_recover_keeps_remote_checkpoint_that_no_longer_needs_an_adapter(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        run = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        stopped = self.registry.stop(run.id, "cancel before setup")
        self.assertTrue(stopped.reserved)
        with patch("factory.isolated_runs.environment.connection_material") as connect:
            self.assertEqual(recover_run(self.root, self.registry, stopped), stopped)
            lost = self.registry.change(
                run.id, lambda current: current.model_copy(update={"lost_resource": True})
            )
            self.assertEqual(recover_run(self.root, self.registry, lost), lost)
            connect.assert_not_called()

    def test_remote_admission_groups_all_pending_requests_and_rechecks_maintenance(self) -> None:
        a = HostTarget(name="a", origin="https://a.example.invalid", key_env="KEY_A")
        b = HostTarget(name="b", origin="https://b.example.invalid", key_env="KEY_B")
        self.root.joinpath(".factory").mkdir()
        host_file = self.root / ".factory/hosts.local.yaml"
        host_file.write_text(
            "hosts:\n  a: {provider: opensandbox, endpoint: https://a.example.invalid, "
            "api_key_env: KEY_A, max_containers: 2}\n"
        )
        queued = [self.remote(n, a) for n in range(1, 101)]
        neighbor = self.remote(101, b)
        local = self.submit(self.request(102))
        groups = self.registry.admit(lambda _config: 4, {b.connection: Reachability()})
        self.assertEqual(groups, {a.connection: a})
        self.assertTrue(self.registry.get(neighbor.id).reserved)
        self.assertTrue(self.registry.get(local.id).reserved)
        self.registry.stop(queued[0].id, "cancel the oldest")
        self.registry.server_state(a, draining=True)
        self.registry.admit(lambda _config: 4, {a.connection: Reachability()})
        self.assertFalse(any(self.registry.get(run.id).reserved for run in queued))
        self.registry.server_state(a, draining=False)
        self.registry.admit(lambda _config: 4, {a.connection: Reachability()})
        self.assertEqual(
            [run.id for run in self.registry.list() if run.target == a and run.reserved],
            [queued[1].id, queued[2].id],
        )
        host_file.write_text(
            host_file.read_text().replace("max_containers: 2", "max_containers: 1")
        )
        self.registry.admit(lambda _config: 5, {a.connection: Reachability()})
        self.assertEqual(sum(run.reserved for run in self.registry.list() if run.target == a), 2)

    def test_remote_create_reconciles_original_attempt_and_one_start_receipt(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="KEY_A")
        run = self.remote(1, target)
        self.registry.admit(lambda _config: 1, {target.connection: Reachability()})
        resource = SandboxResource(id="fixture-1", run_id=run.id, image="fixture:one")
        adapter = create_autospec(OpenSandboxAdapter, instance=True)
        adapter.find.side_effect = [(), (resource,)]
        adapter.create.side_effect = OpenSandboxCreateUnknown("fixture lost the create response")
        adapter.inspect.return_value = resource
        host = Host(self.root)
        with (
            patch.dict("os.environ", {"KEY_A": "fixture-secret"}),
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=adapter),
            patch.object(Environment, "prepare", return_value={}) as preparation,
            patch.object(
                Environment, "observe", return_value=Observation(process="unstarted")
            ) as observe,
            patch.object(Environment, "call", return_value="null") as call,
        ):
            host.tick(self.registry.get(run.id), 0)
            self.assertEqual(self.registry.get(run.id).create_count, 1)
            self.assertIsNotNone(self.registry.get(run.id).create_intent)
            host.tick(self.registry.get(run.id), 0)
            prepared = self.registry.get(run.id)
            self.assertEqual(prepared.resource_id, resource.id)
            self.assertEqual(prepared.operation, "startup")
            self.assertIsNone(prepared.create_intent)
            host.tick(prepared, 0)
            unconfirmed = self.registry.get(run.id)
            assert unconfirmed.start_attempt_id is not None
            lease = Lease(run_id=run.id, dispatch="a" * 32, pool="native")
            self.assertFalse(self.registry.worker_lease(lease, 1))
            observe.return_value = Observation(
                process="alive",
                start_receipt=StartReceipt(
                    run_id=run.id,
                    resource_id=resource.id,
                    start_attempt_id="b" * 32,
                ),
            )
            host.tick(unconfirmed, 0)
            self.assertFalse(self.registry.get(run.id).start_confirmed)
            observe.return_value = Observation(
                process="alive",
                start_receipt=StartReceipt(
                    run_id=run.id,
                    resource_id=resource.id,
                    start_attempt_id=unconfirmed.start_attempt_id,
                ),
            )
            host.tick(self.registry.get(run.id), 0)
            self.assertTrue(self.registry.get(run.id).start_confirmed)
        adapter.create.assert_called_once_with(run.id, "fixture:one")
        preparation.assert_called_once()
        self.assertEqual(call.call_count, 1)

    def test_stop_during_policy_check_prevents_remote_start(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        run = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        resource = SandboxResource(id="fixture-1", run_id=run.id, image="fixture:one")
        prepared = self.registry.change(
            run.id,
            lambda current: current.transition("ready", resource_id=resource.id, prepared_at=1.0),
        )
        entered, release = Event(), Event()
        adapter = create_autospec(OpenSandboxAdapter, instance=True)
        adapter.inspect.return_value = resource

        def pending_policy(_resource: SandboxResource) -> None:
            entered.set()
            self.assertTrue(release.wait(5))

        adapter.verify_egress.side_effect = pending_policy
        host = Host(self.root)
        with (
            patch.dict("os.environ", {"FIXTURE_KEY_A": "fixture-only"}),
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=adapter),
            patch.object(Environment, "observe", return_value=Observation(process="unstarted")),
            patch.object(Environment, "call", return_value="null") as call,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            future = pool.submit(host.tick, prepared, 0)
            try:
                self.assertTrue(entered.wait(5))
                self.registry.stop(run.id, "fixture stop")
            finally:
                release.set()
            future.result(5)
            call.assert_not_called()
            call.return_value = Observation(process="unstarted").model_dump_json()
            host.tick(self.registry.get(run.id), 0)
        archived = self.registry.get(run.id)
        self.assertEqual(archived.operation, "archive")
        self.assertEqual(archived.result, Result(outcome="cancelled", reason="fixture stop"))

    def test_stop_during_remote_start_attachment_prevents_command(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        run = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        resource = SandboxResource(id="fixture-1", run_id=run.id, image="fixture:one")
        prepared = self.registry.change(
            run.id,
            lambda current: current.transition("ready", resource_id=resource.id, prepared_at=1.0),
        )
        adapter = create_autospec(OpenSandboxAdapter, instance=True)
        adapter.inspect.return_value = resource

        def stop_after_attachment(
            _resource: SandboxResource,
            _argv: tuple[str, ...],
            *,
            checkpoint: Callable[[], None] | None = None,
        ) -> str:
            self.registry.stop(run.id, "fixture stop after attachment")
            assert checkpoint is not None
            checkpoint()
            self.fail("A stopped run reached the command sender")

        adapter.call.side_effect = stop_after_attachment
        with (
            patch.dict("os.environ", {"FIXTURE_KEY_A": "fixture-only"}),
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=adapter),
            patch.object(Environment, "observe", return_value=Observation(process="unstarted")),
        ):
            Host(self.root).tick(prepared, 0)
        adapter.call.assert_called_once()
        stopped = self.registry.get(run.id)
        self.assertEqual(stopped.stop_reason, "fixture stop after attachment")
        self.assertFalse(stopped.start_confirmed)

    def assert_no_preparation_after_egress_stop(self, policy_read: int) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        run = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        resource = SandboxResource(id="fixture-1", run_id=run.id, image="fixture:one")
        preparing = self.registry.change(
            run.id, lambda current: current.model_copy(update={"resource_id": resource.id})
        )
        adapter = OpenSandboxAdapter(
            endpoint=target.origin,
            tls=ssl.create_default_context(),
            api_key="fixture-key",
            project_id="fixture-project",
            credential_names=("OPENAI_API_KEY",),
            credential_environment={"OPENAI_API_KEY": "fixture-model"},
        )
        checked = 0

        def verify_policy(_resource: SandboxResource) -> None:
            nonlocal checked
            checked += 1
            if checked == policy_read:
                self.registry.stop(run.id, "fixture stop")

        with (
            patch.dict("os.environ", {"FIXTURE_KEY_A": "fixture-only"}),
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=adapter),
            patch.object(Environment, "reconcile", return_value=resource),
            patch("factory.isolated_runs.environment.package_base", return_value="b" * 40),
            patch.object(adapter, "verify_egress", side_effect=verify_policy),
            patch.object(adapter, "call", return_value="yes\n") as commands,
            patch.object(adapter, "upload") as upload,
            patch.object(adapter, "write_file") as write,
        ):
            Host(self.root).tick(preparing, 0)

        self.assertEqual(checked, policy_read)
        self.assertEqual(self.registry.get(run.id).stop_reason, "fixture stop")
        if policy_read < 3:
            upload.assert_not_called()
            commands.assert_not_called()
        else:
            upload.assert_called_once()
            self.assertFalse(
                any("remote-preflight" in call.args[1] for call in commands.call_args_list)
            )
        write.assert_not_called()

    def test_stop_during_first_preparation_policy_check_prevents_bundle_upload(self) -> None:
        self.assert_no_preparation_after_egress_stop(1)

    def test_stop_during_second_preparation_policy_check_prevents_bundle_upload(self) -> None:
        self.assert_no_preparation_after_egress_stop(2)

    def test_stop_during_final_preparation_policy_check_prevents_credential_write(self) -> None:
        self.assert_no_preparation_after_egress_stop(3)

    def test_definitive_create_rejection_after_stop_settles_the_intent(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        run = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        adapter = create_autospec(OpenSandboxAdapter, instance=True)
        adapter.find.return_value = ()

        def stop_then_reject(_run_id: str, _image: str) -> SandboxResource:
            self.registry.stop(run.id, "fixture stop")
            raise OpenSandboxCreateRejected("fixture permanently refused create")

        adapter.create.side_effect = stop_then_reject
        host = Host(self.root)
        with (
            patch.dict("os.environ", {"FIXTURE_KEY_A": "fixture-only"}),
            patch("factory.isolated_runs.environment.sandbox_adapter", return_value=adapter),
        ):
            host.tick(self.registry.get(run.id), 0)
            stopped = self.registry.get(run.id)
            self.assertEqual(stopped.operation, "stop")
            self.assertIsNone(stopped.create_intent)
            host.tick(stopped, 0)
        self.assertEqual(self.registry.get(run.id).operation, "archive")
        adapter.create.assert_called_once()

    def test_stop_before_create_intent_settles_without_connecting(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        run = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        stopped = self.registry.stop(run.id, "fixture stop before creation")
        with patch("factory.isolated_runs.environment.sandbox_adapter") as adapter:
            Host(self.root).tick(stopped, 0)
            adapter.assert_not_called()
        archived = self.registry.get(run.id)
        self.assertEqual(archived.operation, "archive")
        self.assertEqual(
            archived.result,
            Result(outcome="cancelled", reason="fixture stop before creation"),
        )

    def test_no_progress_at_original_checkpoint_blocks_recovery_after_restart(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="KEY_A")
        run = self.remote(1, target)
        self.registry.admit(lambda _: 1, {target.connection: Reachability()})
        resource = SandboxResource(id="fixture-resource", run_id=run.id, image="fixture:one")
        receipt = StartReceipt(run_id=run.id, resource_id=resource.id, start_attempt_id="a" * 32)
        run = self.registry.change(
            run.id,
            lambda current: current.transition("ready").transition(
                "started",
                resource_id=resource.id,
                start_attempt_id=receipt.start_attempt_id,
                start_confirmed=True,
            ),
        )
        journal = JournalStatus(revision=1, status="active", nodes={}, answers={})
        observation = Observation(
            process="alive",
            journal="fixture-journal",
            journal_status=journal,
            start_receipt=receipt,
        )
        remote = create_autospec(Environment, instance=True)
        remote.reconcile.return_value = resource
        remote.observe.return_value = observation
        host = Host(self.root)

        with patch("factory.isolated_runs.host.Environment", return_value=remote):
            host.tick(run, 0)
            for _ in range(2):
                remote.observe.side_effect = OpenSandboxUnavailable("Connection interrupted")
                host.tick(host.registry.get(run.id), 0)
                disconnected = host.registry.get(run.id)
                self.assertEqual(disconnected.operation, "observation")
                self.assertEqual(disconnected.wait_reason, "connectivity")
                remote.observe.side_effect = None
                host.tick(disconnected, 0)
                self.assertIsNone(host.registry.get(run.id).wait_reason)

            remote.observe.return_value = observation.model_copy(update={"unresolved_nodes": ["a"]})
            host.tick(host.registry.get(run.id), 0)
            self.assertEqual(host.registry.get(run.id).operation, "reconciliation")
            host = Host(self.root)
            remote.observe.return_value = observation
            for _ in range(3):
                host.tick(host.registry.get(run.id), 0)
                blocked = host.registry.get(run.id)
                self.assertEqual(blocked.operation, "reconciliation")
                self.assertEqual(blocked.recovery_seen, (blocked.recovery_hold,))
                self.assertEqual(blocked.public()["next_action"], "recover")
                self.assertTrue(blocked.reserved)

            remote.observe.return_value = observation.model_copy(
                update={"journal_status": journal.model_copy(update={"revision": 2})}
            )
            host.tick(blocked, 0)

        resumed = host.registry.get(run.id)
        self.assertEqual(resumed.operation, "observation")
        self.assertIsNone(resumed.recovery_hold)
        self.assertNotEqual(resumed.recovery_seen, blocked.recovery_seen)
        remote.call.assert_not_called()

    def test_request_is_replayed_before_mutable_inputs_are_read(self) -> None:
        run = self.request(1)

        def unexpected() -> Run:
            self.fail("Retry recaptured mutable inputs")

        self.assertFalse(self.registry.list())
        self.assertFalse((self.root / ".factory").exists())
        self.assertEqual(self.submit(run), run)
        self.assertEqual(Registry(self.root).submit(run.request, run.config_path, unexpected), run)
        with self.assertRaisesRegex(Invalid, "different inputs"):
            self.registry.submit(
                run.request.model_copy(update={"task": "different"}), run.config_path, unexpected
            )
        self.assertEqual(self.registry.list(), [run])

    def test_wait_totals_union_overlapping_workers_and_preserve_missing_values(self) -> None:
        measurements = wait_totals(
            (
                WaitSpan(reason="worker_pool", began_at=3.0, ended_at=8.0),
                WaitSpan(reason="worker_pool", began_at=6.0, ended_at=11.0),
                WaitSpan(reason="worker_pool", began_at=12.0),
                WaitSpan(reason="connectivity", began_at=17.0),
                WaitSpan(reason="owner", began_at=24.0, ended_at=24.0),
            )
        )
        self.assertEqual(measurements["worker_pool"], {"measured_seconds": 8.0, "incomplete": 1})
        self.assertEqual(measurements["connectivity"], {"measured_seconds": None, "incomplete": 1})
        self.assertEqual(measurements["owner"], {"measured_seconds": 0.0, "incomplete": 0})

    def test_provider_pause_recommends_rechecking_the_same_session_when_due(self) -> None:
        run = self.submit(self.request(2))
        self.registry.admit(lambda _: 1)
        run = self.registry.change(
            run.id, lambda latest: latest.transition("ready").transition("started")
        )
        live: dict[str, object] = {
            "probe": "ok",
            "resource_state": "running",
            "coordinator": "alive",
        }
        for kind, resume, reason, action in (
            ("authorization", None, "provider_authorization", "inspect"),
            ("retry", None, "provider_pause_without_deadline", "inspect"),
            ("retry", 101.0, "provider_pause", "wait"),
            ("retry", 100.0, "provider_retry_due", "recheck"),
            ("rate_limit", 99.0, "provider_retry_due", "recheck"),
        ):
            with self.subTest(kind=kind, resume_after=resume):
                live["routes"] = [{"provider_pause": {"kind": kind, "resume_after": resume}}]
                self.assertEqual(_assessment(run, live, 100.0), ("waiting", reason, action))

    def test_retro_keeps_run_and_worker_wait_intervals_after_archive(self) -> None:
        run = self.submit(self.request(2))
        self.registry.admit(lambda _: 1)
        first, second = "a" * 32, "b" * 32

        def checkpoint(reason: WaitReason | None, now: float) -> None:
            with patch("factory.database.sqlite.isolated_run_registry.time.time", return_value=now):
                self.registry.change(
                    run.id, lambda stored: stored.model_copy(update={"wait_reason": reason})
                )
            self.registry = Registry(self.root)

        checkpoint("host_slot", 100.0)
        checkpoint("host_slot", 500.0)
        checkpoint(None, 820.0)
        with database(self.root) as connection:
            connection.executemany(
                """INSERT INTO worker_requests(run_id,dispatch_id,pool,source,status,requested_at,
                granted_at) VALUES (?, ?, 'native', 'isolated', 'granted', 820, 1060)""",
                [(run.id, first), (run.id, second)],
            )

        host = Host(self.root)
        pause: ProviderPause = {"kind": "retry", "resume_after": None}
        paused = [
            RoleRoute(dispatch_id=dispatch, provider_pause=pause) for dispatch in (first, second)
        ]
        for now, routes in (
            (1060.0, paused),
            (1120.0, []),
            (1300.0, [RoleRoute(dispatch_id=first, provider_pause_ended=True)]),
        ):
            with patch("factory.isolated_runs.host.time.time", return_value=now):
                host.observe_facts(
                    self.registry.get(run.id),
                    Observation(process="alive", journal="fixture-journal", role_routes=routes),
                )
            host = Host(self.root)
        archived = self.registry.change(
            run.id,
            lambda latest: latest.transition(
                "failed", result=Result(outcome="failed", reason="fixture")
            ),
        )
        archived = archived.model_copy(update={"journal": None})
        location, identity = seal(self.root, archived, Environment(self.root, archived), None)
        self.registry.change(
            run.id,
            lambda latest: latest.transition("retained", archive=location, archive_sha256=identity),
        )
        self.registry.finalize(run.id)
        retro = retro_summary(self.root, run.id)
        self.assertIsNotNone(retro)
        assert retro is not None
        self.assertEqual(
            retro["run_waits"], {"host_slot": {"measured_seconds": 720.0, "incomplete": 0}}
        )
        self.assertEqual(
            retro["worker_waits"],
            {
                first: {
                    "worker_pool": {"measured_seconds": 240.0, "incomplete": 0},
                    "provider": {"measured_seconds": 240.0, "incomplete": 0},
                },
                second: {
                    "worker_pool": {"measured_seconds": 240.0, "incomplete": 0},
                    "provider": {"measured_seconds": None, "incomplete": 1},
                },
            },
        )
        self.assertEqual(
            retro["waits"],
            {
                "host_slot": {"measured_seconds": 720.0, "incomplete": 0},
                "worker_pool": {"measured_seconds": 240.0, "incomplete": 0},
                "provider": {"measured_seconds": 240.0, "incomplete": 1},
            },
        )

    def test_remote_owner_deadline_uses_original_question_epoch_and_timely_answer(self) -> None:
        target = HostTarget(name="a", origin="https://a.example.invalid", key_env="FIXTURE_KEY_A")
        question = Question(id="fixture-question", text="Continue?", opened_at=100.0)
        deadline = 100.0 + ANSWER_LIMIT
        reply = Answer(question=question.id, text="Continue")
        host = Host(self.root)

        def waiting(number: int) -> Run:
            run = self.remote(number, target)
            self.registry.admit(lambda _: 2, {target.connection: Reachability()})
            return self.registry.change(
                run.id,
                lambda current: (
                    current.transition("ready")
                    .transition("started")
                    .transition(
                        "question",
                        question=question,
                        question_at=question.opened_at,
                    )
                ),
            )

        first, second = waiting(1), waiting(2)
        with patch("factory.isolated_runs.host.time.time", return_value=deadline - 1):
            accepted = answer(self.registry, first.id, reply)
        with patch("factory.isolated_runs.host.time.time", return_value=deadline):
            self.assertEqual(answer(self.registry, first.id, reply), accepted)
            self.assertEqual(host.expire_question(accepted), accepted)
            with self.assertRaisesRegex(Invalid, "deadline expired"):
                answer(self.registry, second.id, reply)
            timed_out = host.expire_question(second)
        self.assertEqual(timed_out.stop_reason, TIMEOUT_REASON)
        self.assertTrue(timed_out.reserved)
        self.assertEqual(timed_out.public()["answer_deadline"], deadline)

    def test_one_slot_for_both_modes_with_two_concurrent_admissions(self) -> None:
        one, two = [self.submit(self.request(number)) for number in (1, 2)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: Registry(self.root).admit(lambda _config: 1), range(2)))
        self.assertTrue(self.registry.get(one.id).reserved)
        self.assertFalse(self.registry.get(two.id).reserved)
        self.registry.admit(lambda _config: 2)
        self.assertTrue(self.registry.get(two.id).reserved)

    def test_submission_during_idle_handoff_is_observed_by_a_host(self) -> None:
        run = self.request(1)
        passes: list[Host] = []

        def idle_pass(host: Host) -> None:
            passes.append(host)
            if len(passes) == 1:
                self.submit(run)
                wake(self.root, start=lambda *_args, **_kwargs: serve(self.root))
            else:
                self.registry.stop(run.id, "idle handoff fixture settled")

        with patch.object(Host, "serve", new=idle_pass):
            serve(self.root)
        self.assertEqual(len(passes), 2)
        self.assertIsNotNone(self.registry.get(run.id).finished_at)

    def test_host_status_retains_the_original_ticket_and_acknowledged_answer(self) -> None:
        run = self.submit(self.request(1))
        reply = Answer(question="previous-question", text="Proceed")
        progress = JournalStatus(
            revision=3,
            status="active",
            nodes={"write": NodeStatus(status="running", attempt=1, dispatch_id="a" * 32)},
            answers={reply.question: reply.text},
        )
        run = self.registry.change(
            run.id, lambda current: current.model_copy(update={"answer": reply})
        )
        Host(self.root).observe_facts(run, Observation(process="alive", journal_status=progress))
        saved = Registry(self.root).get(run.id)
        self.assertEqual(saved.public(detail=True)["journal_status"], progress.model_dump())
        self.assertEqual(saved.public(detail=True)["answer"], reply.model_dump())
        summary = saved.public()["journal_status"]
        assert isinstance(summary, dict)
        self.assertNotIn("answers", summary)
        self.assertNotIn("answer", saved.public())

    def test_dependency_blocks_only_that_request_and_uses_pinned_accepted_sha(self) -> None:
        parent = self.submit(self.request(1))
        child = self.submit(self.request(2, predecessor=parent.id))
        unrelated = self.submit(self.request(3))
        for _ in range(3):
            self.registry.admit(lambda _config: 2)
        self.assertFalse(self.registry.get(child.id).reserved)
        self.assertTrue(self.registry.get(unrelated.id).reserved)
        self.registry.change(
            parent.id,
            lambda run: run.model_copy(
                update={
                    "reserved": False,
                    "finished_at": 4.0,
                    "result": Result(outcome="completed", reason="accepted", accepted_sha=ACCEPTED),
                }
            ),
        )
        self.registry.admit(lambda _config: 2)
        admitted = self.registry.get(child.id)
        self.assertTrue(admitted.reserved)
        self.assertIsNotNone(admitted.base)
        assert admitted.base is not None
        self.assertEqual(admitted.base.commit, ACCEPTED)

    def test_queue_cancel_and_retarget_cycle_leave_no_environment(self) -> None:
        parent = self.submit(self.request(1))
        child = self.submit(self.request(2, predecessor=parent.id))
        grandchild = self.submit(self.request(3, predecessor=child.id))
        with self.assertRaisesRegex(Invalid, "cycle"):
            self.registry.retarget(child.id, grandchild.id)
        cancelled = self.registry.stop(child.id, "owner stop")
        self.assertEqual(self.registry.stop(child.id, "repeat"), cancelled)
        self.assertEqual(cancelled.result, Result(outcome="cancelled", reason="owner stop"))
        self.assertFalse(cancelled.reserved)
        self.assertIsNone(cancelled.resource_id)

    def test_worker_limits_are_shared_per_pool_and_do_not_overbook_on_retry(self) -> None:
        one, two = [self.submit(self.request(number)) for number in (1, 2)]
        self.registry.admit(lambda _config: 2)
        self.registry.admit(lambda _config: 2)
        native_one = Lease(run_id=one.id, dispatch="c" * 32, pool="native")
        native_two = Lease(run_id=two.id, dispatch="d" * 32, pool="native")
        acp_two = Lease(run_id=two.id, dispatch="e" * 32, pool="acpx:remote")
        self.assertTrue(self.registry.worker_lease(native_one, 1))
        registry = Registry(self.root)
        self.assertTrue(registry.worker_lease(native_one, 1))
        self.assertFalse(registry.worker_lease(native_two, 1))
        self.assertTrue(registry.worker_lease(acp_two, 1))
        registry.release_workers(one.id, [native_one.dispatch])
        self.assertFalse(registry.worker_lease(native_one, 1))
        self.assertTrue(registry.worker_lease(native_two, 1))

    def test_stop_retires_waiting_worker_without_releasing_granted_assignment(self) -> None:
        first, cancelled, later = [self.submit(self.request(number)) for number in (1, 2, 3)]
        self.registry.admit(lambda _: 3)
        first_request = Lease(run_id=first.id, dispatch="a" * 32, pool="native")
        waiting = Lease(run_id=cancelled.id, dispatch="b" * 32, pool="native")
        next_request = Lease(run_id=later.id, dispatch="c" * 32, pool="native")
        already_granted = Lease(run_id=cancelled.id, dispatch="d" * 32, pool="acpx:other")
        self.assertTrue(self.registry.worker_lease(first_request, 1))
        self.assertFalse(self.registry.worker_lease(waiting, 1))
        self.assertTrue(self.registry.worker_lease(already_granted, 1))
        self.registry.stop(cancelled.id, "owner stop")
        self.registry.release_workers(first.id, [first_request.dispatch])
        registry = Registry(self.root)
        self.assertTrue(registry.worker_lease(next_request, 1))
        with database(self.root) as db:
            statuses = dict(db.execute("SELECT dispatch_id, status FROM worker_requests"))
        self.assertEqual(statuses[waiting.dispatch], "released")
        self.assertEqual(statuses[already_granted.dispatch], "granted")

    def test_shared_claim_cannot_overtake_isolated_lease_after_preview(self) -> None:
        shared = WorkflowFixture(self.addCleanup)
        shared.config["_limits"]["native"] = 2
        shared.init()
        selected = shared.ledger.root / ".factory/factory.yaml"
        selected.parent.mkdir(exist_ok=True)
        policy = yaml.safe_load(Path(shared.config["_path"]).read_text(encoding="utf-8"))
        policy["native"]["max_parallel_agents"] = 1
        selected.write_text(yaml.safe_dump(policy), encoding="utf-8")
        registry = Registry(shared.ledger.root)
        run = self.request(1)
        registry.submit(run.request, run.config_path, lambda: run)
        registry.admit(lambda _config: 1)
        lease = Lease(run_id=run.id, dispatch="b" * 32, pool="native")
        next_lease = Lease(run_id=run.id, dispatch="c" * 32, pool="native")
        available = shared.ledger.worker_pool_available

        def grant_between_preview_and_save(pool: str, profile_limit: int) -> bool:
            allowed = available(pool, profile_limit)
            self.assertTrue(registry.worker_lease(lease, 1))
            return allowed

        with (
            patch.object(shared.ledger, "worker_pool_available", grant_between_preview_and_save),
            self.assertRaisesRegex(Invalid, "QUEUED_CAPACITY"),
        ):
            shared.claim("write-label")
        self.assertEqual(shared.ledger.read()["nodes"]["write-label"]["status"], "pending")
        self.assertFalse(available("native", 2))
        registry.release_workers(run.id, [lease.dispatch])
        shared.claim("write-label")
        self.assertFalse(available("native", 2))
        self.assertFalse(registry.worker_lease(next_lease, 1))

    def test_shared_cli_can_join_an_already_full_pool_without_dispatching(self) -> None:
        shared = WorkflowFixture(self.addCleanup)
        shared.init()
        root = shared.ledger.root
        selected = root / ".factory/factory.yaml"
        policy = yaml.safe_load(Path(shared.config["_path"]).read_text(encoding="utf-8"))
        policy["native"]["max_parallel_agents"] = 1
        selected.write_text(yaml.safe_dump(policy), encoding="utf-8")
        registry = Registry(root)
        run = self.request(1)
        registry.submit(run.request, run.config_path, lambda: run)
        registry.admit(lambda _: 1)
        active = Lease(run_id=run.id, dispatch="b" * 32, pool="native")
        newcomer = Lease(run_id=run.id, dispatch="c" * 32, pool="native")
        self.assertTrue(registry.worker_lease(active, 1))
        args = ["workflow", "--workspace", str(root)]
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main([*args, "status", "--json"]), 0)
        status = json.loads(output.getvalue())["result"]
        node = "write-label"
        ticket = status["assignment_tickets"][node]
        self.assertNotIn(node, status["runnable"])
        self.assertEqual(status["blockers"][node], "QUEUED_CAPACITY")
        with database(root) as db:
            self.assertIsNone(
                db.execute(
                    "SELECT status FROM worker_requests WHERE dispatch_id=?", (ticket,)
                ).fetchone()
            )
        claim = [*args, "claim", node, "--ticket", ticket, "--json"]
        with redirect_stdout(io.StringIO()):
            self.assertNotEqual(main(claim), 0)
        self.assertEqual(shared.ledger.read()["nodes"][node]["status"], "pending")
        with database(root) as db:
            self.assertEqual(
                db.execute(
                    "SELECT status FROM worker_requests WHERE dispatch_id=?", (ticket,)
                ).fetchone(),
                ("waiting",),
            )
        registry.release_workers(run.id, [active.dispatch])
        self.assertFalse(registry.worker_lease(newcomer, 1))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(claim), 0)
        self.assertEqual(shared.ledger.read()["nodes"][node]["dispatch_id"], ticket)

    def test_review_worker_holds_the_same_pool_until_a_terminal_observation(self) -> None:
        owner, neighbor = [self.submit(self.request(number)) for number in (1, 2)]
        self.registry.admit(lambda _config: 2)
        self.registry.admit(lambda _config: 2)
        review_id = "code-review-" + "a" * 28
        review_worker = Lease(
            run_id=owner.id, dispatch="b" * 32, pool="native", review_id=review_id
        )
        next_worker = Lease(run_id=neighbor.id, dispatch="c" * 32, pool="native")
        binding = Binding(
            run_id=owner.id,
            workspace=str(self.root),
            config_path=".factory/factory.yaml",
            task="task",
            mode="container",
        )
        control = self.root / "control"
        leases = control / "leases"
        leases.mkdir(parents=True)
        atomic_json(control / "start.json", binding.model_dump(mode="json"))
        for suffix in ("request", "granted"):
            (leases / f"{review_worker.dispatch}.{suffix}").write_text(
                review_worker.model_dump_json(), encoding="utf-8"
            )
        attempt = Attempt(
            role="reviewer", node="reviewer", dispatch=review_worker.dispatch, number=1
        )
        repository = current_database().processes
        review = repository.create(
            self.root,
            ProcessRun(
                run_id=review_id,
                process="code-review",
                subject={},
                definitions={},
                handlers={},
                state=ProcessState(phase="review", attempts={"reviewer": [attempt]}),
                revision=0,
            ),
        )
        self.assertTrue(self.registry.worker_lease(review_worker, 1))
        self.assertFalse(self.registry.worker_lease(next_worker, 1))
        self.assertEqual(settled_review_workers(control, binding), [])
        review.state.attempts["reviewer"][0].status = "done"
        repository.save(self.root, review, "receipt", "submit", "finished", {})
        settled = settled_review_workers(control, binding)
        self.assertEqual(settled, [review_worker.dispatch])
        self.registry.release_workers(owner.id, settled)
        self.assertTrue(self.registry.worker_lease(next_worker, 1))

    def test_admission_follows_the_definition_pinned_to_each_request(self) -> None:
        first = self.submit(self.request(1))
        revised = GRAPH.replace("admitted, target: prepare", "admitted, target: preflight")
        revised = revised.replace("  prepare:\n", "  preflight:\n")
        second = self.submit(
            self.request(2).model_copy(
                update={"definition": revised, "definition_sha256": digest(revised.encode())}
            )
        )
        self.registry.admit(lambda _config: 2)
        self.registry.admit(lambda _config: 2)
        snapshots = Registry(self.root)
        self.assertEqual(snapshots.get(first.id).stage, "prepare")
        self.assertEqual(snapshots.get(second.id).stage, "preflight")
        self.assertEqual(snapshots.get(second.id).operation, "preparation")

    def test_requested_publication_survives_slot_release_and_registry_reopen(self) -> None:
        original = self.request(1)
        destination = BranchDelivery(branch="feature/fixture")
        request = original.request.model_copy(update={"delivery": destination})
        run = self.submit(original.model_copy(update={"request": request}))
        self.assertFalse(self.registry.pending_publication())
        self.registry.change(
            run.id,
            lambda record: record.model_copy(
                update={
                    "result": Result(outcome="completed", reason="accepted", accepted_sha=ACCEPTED),
                    "archive": "archive",
                    "reserved": True,
                    "stage": "finalize",
                }
            ),
        )
        self.registry.finalize(run.id)
        registry = Registry(self.root)
        self.assertEqual(registry.pending_publication()[0].request.delivery, destination)
        self.assertFalse(registry.get(run.id).reserved)
        registry.change(
            run.id, lambda record: record.model_copy(update={"requested_delivery_done": True})
        )
        self.assertFalse(registry.pending_publication())
