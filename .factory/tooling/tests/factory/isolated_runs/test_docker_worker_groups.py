import io
import json
import os
import socketserver
import subprocess
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Literal
from unittest import TestCase, skipUnless
from unittest.mock import MagicMock, Mock, call, patch

import pytest
from pydantic import ValidationError

from factory.contracts.admission import WorkerAdmission, WorkerBinding, WorkerScope
from factory.contracts.runs import RunAddress
from factory.database.sqlite.isolated_run_registry import Registry
from factory.environment import settings, use_environment
from factory.isolated_runs import docker_worker_groups as groups
from factory.isolated_runs.binding import Lease, worker_ticket
from factory.isolated_runs.docker import Container, DockerAdapter
from factory.isolated_runs.docker_worker_groups import DockerWorkerGroups, GroupRequest, _scope
from factory.isolated_runs.linux_supervisor import Attempt
from factory.isolated_runs.probe_deadline import bounded_call, probe_deadline, time_left
from factory.runtime.workflow_core import atomic_json


@pytest.mark.level("unit")
class GroupRequestTests(TestCase):
    def test_caller_cannot_select_host_pid_or_path(self) -> None:
        scope = WorkerScope(
            address=RunAddress(factory_id="factory", run_id="run-abcdabcdabcd"),
            resource_id="e" * 64,
            start_attempt_id="f" * 32,
        )
        valid = {"action": "hello", "scope": scope.model_dump(mode="json")}
        self.assertEqual(
            GroupRequest.model_validate(valid), GroupRequest(action="hello", scope=scope)
        )
        for field, value in (("pid", 2345), ("path", "/sys/fs/cgroup")):
            with self.subTest(field=field):
                with self.assertRaises(ValidationError) as caught:
                    GroupRequest.model_validate({**valid, field: value})
                self.assertEqual(
                    [(error["loc"], error["type"]) for error in caught.exception.errors()],
                    [((field,), "extra_forbidden")],
                )


@pytest.mark.level("integration")
class DockerWorkerGroupTests(TestCase):
    def setUp(self) -> None:
        self.scope = WorkerScope(
            address=RunAddress(factory_id="factory", run_id="run-abcdabcdabcd"),
            resource_id="e" * 64,
            start_attempt_id="f" * 32,
        )
        self.groups = object.__new__(DockerWorkerGroups)
        self.groups.scope = self.scope
        self.groups.uid = 1000

    def test_reconnected_group_requests_have_independent_provider_deadlines(self) -> None:
        for sandbox in (False, True):
            with self.subTest(sandbox=sandbox):
                self._check_reconnected_requests(sandbox)

    def _check_reconnected_requests(self, sandbox: bool) -> None:
        resource = Container(
            self.scope.address.run_id, self.scope.resource_id, "image", True, "running", None, False
        )
        registry = Mock(spec=Registry)
        registry.get.return_value = SimpleNamespace(
            reserved=True,
            resource_id=self.scope.resource_id,
            start_attempt_id=self.scope.start_attempt_id,
        )
        engine = Mock(spec=DockerAdapter)
        directory = MagicMock(spec=Path)
        directory.__truediv__.return_value.exists.return_value = False
        directory.__truediv__.return_value.is_symlink.return_value = False
        now = 100.0
        budgets: list[float] = []

        def inspect(*_args: str) -> Container:
            self.assertEqual(settings(), {"project": "owner"})
            remaining = time_left()
            assert remaining is not None
            budgets.append(remaining)
            if len(budgets) == 2:
                raise subprocess.TimeoutExpired("inspect", remaining)
            return resource

        engine.inspect.side_effect = inspect

        def connect() -> DockerWorkerGroups:
            self.assertEqual(time_left(), 4.0)
            return DockerWorkerGroups(
                engine,
                registry,
                self.scope,
                resource,
                directory,
                directory,
                sandbox_inspect=inspect if sandbox else None,
            )

        with (
            patch("time.monotonic", side_effect=lambda: now),
            patch.object(groups, "os") as system,
            patch.object(groups, "Path"),
            patch.object(groups, "_scope", return_value=directory),
            patch.object(groups, "_cgroup", return_value=directory),
            patch.object(groups, "_worker_uid", return_value=1001),
            patch.object(groups, "group_identity", return_value="fixture"),
            patch.object(groups, "_atomic_receipt"),
            patch.object(groups, "_peer", return_value=(1234, 1000)),
            patch.object(groups, "threading"),
            patch.object(socketserver, "ThreadingUnixStreamServer") as server,
            patch.object(DockerWorkerGroups, "_verify_directory"),
        ):
            system.geteuid.return_value = 1000
            with use_environment({"project": "owner"}):
                bounded_call(4.0, connect)
            handler = server.call_args.args[1]
            payload = GroupRequest(action="hello", scope=self.scope).model_dump_json().encode()
            for expected in (True, False, True):
                now += 20
                reply = io.BytesIO()
                request = SimpleNamespace(
                    request=Mock(), rfile=io.BytesIO(payload + b"\n"), wfile=reply
                )
                with use_environment({"project": "caller"}), probe_deadline(now + 1):
                    handler.handle(request)
                    self.assertEqual(time_left(), 1.0)
                    self.assertEqual(settings(), {"project": "caller"})
                self.assertIs(json.loads(reply.getvalue())["ok"], expected)
            self.assertEqual(budgets, [4.0, 4.0, 4.0])

    def test_detached_payload_needs_matching_worker_start_before_cgroup(self) -> None:
        resource = Container(
            self.scope.address.run_id,
            self.scope.resource_id,
            "sha256:" + "3" * 64,
            True,
            "running",
            None,
            False,
            project_id=self.scope.address.factory_id,
            start_attempt_id="b" * 32,
            runtime_sha256="a" * 64,
        )
        with (
            patch("factory.isolated_runs.docker_worker_groups.os.geteuid", return_value=1000),
            patch("factory.isolated_runs.docker_worker_groups._scope") as cgroup,
            pytest.raises(ValueError, match="another worker start"),
        ):
            DockerWorkerGroups(
                Mock(spec=DockerAdapter),
                Mock(spec=Registry),
                self.scope,
                resource,
                Path("/fixture/exchange"),
                Path("/fixture/receipts"),
            )
        cgroup.assert_not_called()

    def confirmed_worker(self, *, review: bool = True) -> tuple[Lease, Path, Attempt]:
        if not hasattr(os, "geteuid"):
            self.skipTest("Worker identity requires a POSIX effective UID")
        root = Path(self.enterContext(TemporaryDirectory()))
        self.groups.path = root / "worker-groups.sock"
        self.groups.receipts = root / "receipts"
        self.groups.receipts.mkdir(mode=0o700)
        self.groups.cgroup = root / "container-cgroup"
        self.groups.pid_namespace = 123
        self.groups.uid = os.geteuid()
        self.groups.worker_uid = self.groups.uid + 1
        leases = root / "leases"
        leases.mkdir(mode=0o700)
        lease = Lease(
            run_id=self.scope.address.run_id,
            dispatch="a" * 32,
            pool="test-pool",
            review_id="code-review-" + "0" * 28 if review else None,
        )
        path = leases / f"{lease.dispatch}.request"
        atomic_json(path, lease.model_dump())
        logical = "managed-review-decision" if review else "writer"
        physical = "review-dac7381a9981b19eb4e5d15a" if review else logical
        handle = f"{lease.run_id}-{physical}-e2"
        attempt = Attempt(lease.run_id, physical, lease.dispatch, "b" * 64, handle, 2)
        admission = WorkerAdmission(
            ticket=worker_ticket(self.scope, lease),
            binding=WorkerBinding(node_id=logical, handle=handle, generation=2),
        )
        registry = Mock(spec=Registry)
        registry.get.return_value = SimpleNamespace(
            id=lease.run_id,
            reserved=True,
            resource_id=self.scope.resource_id,
            start_attempt_id=self.scope.start_attempt_id,
            worker_admissions={lease.dispatch: admission},
        )
        self.groups.registry = registry
        self.enterContext(patch.object(self.groups, "_same_container"))
        self.enterContext(
            patch(
                "factory.isolated_runs.docker_worker_groups._cgroup",
                return_value=self.groups.cgroup,
            )
        )
        proc = self.enterContext(patch("factory.isolated_runs.docker_worker_groups.Path"))
        proc.return_value.stat.return_value.st_ino = self.groups.pid_namespace
        return lease, path, attempt

    def test_confirmed_review_groups_keep_logical_binding_and_use_physical_attempt(self) -> None:
        lease, _, attempt = self.confirmed_worker()
        ticket = worker_ticket(self.scope, lease)
        with (
            patch(
                "factory.isolated_runs.docker_worker_groups.prepare_group", return_value="group"
            ) as prepare,
            patch.object(self.groups, "_apply_group") as operate,
            patch.object(self.groups.registry, "check_worker_grant") as check_grant,
        ):
            self.assertEqual(
                self.groups.apply(
                    1234,
                    self.groups.uid,
                    GroupRequest(action="prepare", scope=self.scope, attempt=attempt),
                ),
                {"identity": "group"},
            )
            actions: tuple[Literal["join", "stop", "release"], ...] = ("join", "stop", "release")
            for action in actions:
                self.groups.apply(
                    1234,
                    self.groups.uid,
                    GroupRequest(
                        action=action, scope=self.scope, attempt=attempt, identity="group"
                    ),
                )
                operate.assert_called_with(
                    action, self.groups.cgroup / attempt.dispatch_id, attempt, "group", 1234
                )
            prepare.assert_called_once_with(
                self.groups.cgroup, self.groups.receipts, attempt, worker_uid=self.groups.worker_uid
            )
            self.assertEqual(check_grant.call_args_list, [call(ticket), call(ticket)])

    def test_confirmed_review_groups_reject_other_attempt_identities(self) -> None:
        _, _, attempt = self.confirmed_worker()
        with patch("factory.isolated_runs.docker_worker_groups.prepare_group") as prepare:
            for wrong in (
                replace(attempt, node_id="managed-review-decision"),
                replace(attempt, node_id="review-" + "c" * 24),
                replace(attempt, handle="other-session"),
                replace(attempt, generation=3),
                replace(attempt, run_id="run-ffffffffffff"),
                replace(attempt, dispatch_id="c" * 32),
            ):
                with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                    self.groups.apply(
                        1234,
                        self.groups.uid,
                        GroupRequest(action="prepare", scope=self.scope, attempt=wrong),
                    )
            prepare.assert_not_called()

    def test_confirmed_review_groups_require_private_ticket_matched_lease(self) -> None:
        lease, path, attempt = self.confirmed_worker()
        request = GroupRequest(action="stop", scope=self.scope, attempt=attempt, identity="group")
        with patch.object(self.groups, "_apply_group") as operate:
            for update in (
                {"review_id": "code-review-" + "1" * 28},
                {"review_id": None},
                {"pool": "other-pool"},
                {"dispatch": "c" * 32},
            ):
                atomic_json(path, lease.model_copy(update=update).model_dump())
                with (
                    self.subTest(update=update),
                    self.assertRaisesRegex(
                        ValueError, "Docker worker lease differs from its ticket"
                    ),
                ):
                    self.groups.apply(1234, self.groups.uid, request)
            atomic_json(path, lease.model_dump())
            path.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "Docker worker lease file is not private"):
                self.groups.apply(1234, self.groups.uid, request)
            path.chmod(0o600)
            saved = path.rename(path.with_suffix(".saved"))
            path.symlink_to(saved)
            with self.assertRaises(OSError):
                self.groups.apply(1234, self.groups.uid, request)
            path.unlink()
            path.mkdir()
            with self.assertRaisesRegex(ValueError, "Docker worker lease file is not private"):
                self.groups.apply(1234, self.groups.uid, request)
            operate.assert_not_called()

    def test_confirmed_ordinary_worker_keeps_its_node_identity(self) -> None:
        _, _, attempt = self.confirmed_worker(review=False)
        with patch(
            "factory.isolated_runs.docker_worker_groups.prepare_group", return_value="group"
        ) as prepare:
            request = GroupRequest(action="prepare", scope=self.scope, attempt=attempt)
            self.assertEqual(
                self.groups.apply(1234, self.groups.uid, request), {"identity": "group"}
            )
            wrong = replace(attempt, node_id="review-" + "c" * 24)
            with self.assertRaisesRegex(ValueError, "differs from the confirmed worker attempt"):
                self.groups.apply(
                    1234,
                    self.groups.uid,
                    GroupRequest(action="prepare", scope=self.scope, attempt=wrong),
                )
            prepare.assert_called_once()

    def test_wrong_resource_and_user_make_no_external_observation(self) -> None:
        foreign = self.scope.model_copy(update={"resource_id": "d" * 64})
        with patch.object(self.groups, "_same_container") as inspect:
            with self.assertRaisesRegex(ValueError, "Wrong worker group peer"):
                self.groups.apply(1234, 1000, GroupRequest(action="hello", scope=foreign))
            with self.assertRaisesRegex(ValueError, "Wrong worker group peer"):
                self.groups.apply(1234, 1001, GroupRequest(action="hello", scope=self.scope))
        inspect.assert_not_called()

    def test_running_docker_outside_own_delegation_is_rejected(self) -> None:
        resource = Container(
            run_id=self.scope.address.run_id,
            id=self.scope.resource_id,
            image_id="image",
            running=True,
            status="running",
            exit_code=None,
            oom_killed=False,
            init_pid=2345,
        )
        cgroup = Path(f"/sys/fs/cgroup/system.slice/docker-{resource.id}.scope")
        with (
            patch("factory.isolated_runs.docker_worker_groups._cgroup", return_value=cgroup),
            patch.object(Path, "resolve", return_value=cgroup),
            self.assertRaisesRegex(ValueError, "outside the rootless Control boundary"),
        ):
            _scope(resource, 1000)

    @skipUnless(os.name == "posix", "Supervisor lock requires POSIX")
    def test_noncreation_seals_exact_attempt_only_after_proving_absence(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            self.groups.receipts = root / "receipts"
            self.groups.receipts.mkdir(mode=0o700)
            self.groups.cgroup_identity = "own-cgroup"
            attempt = Attempt(self.scope.address.run_id, "writer", "a" * 32, "b" * 64, "s", 0)
            group = root / attempt.dispatch_id
            group.mkdir()
            with self.assertRaisesRegex(ValueError, "unconfirmed"):
                self.groups._prove_uncreated(group, attempt)
            sealed = self.groups.receipts / f"{attempt.dispatch_id}.sealed.json"
            self.assertFalse(sealed.exists())
            group.rmdir()
            answer = self.groups._prove_uncreated(group, attempt)
            self.assertEqual(answer, self.groups._prove_uncreated(group, attempt))
            self.assertEqual(answer["kind"], "not_created")
            self.assertTrue(sealed.is_file())
