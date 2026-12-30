"""Control's cgroup operations for one running rootless container."""

import json
import os
import signal
import socket
import socketserver
import stat
import struct
import threading
from collections.abc import Callable
from contextlib import suppress
from contextvars import copy_context
from dataclasses import asdict
from functools import partial
from hashlib import sha256
from pathlib import Path
from traceback import extract_tb
from typing import Literal, cast

from factory.contracts.admission import WorkerScope, WorkerTicket
from factory.database.sqlite.isolated_run_registry import Registry
from factory.isolated_runs.binding import Lease, review_transport_node, worker_ticket
from factory.isolated_runs.contracts import Record
from factory.isolated_runs.docker import Container, DockerAdapter
from factory.isolated_runs.linux_supervisor import (
    Attempt,
    _atomic_receipt,
    _session,
    group_identity,
    prepare_group,
    stop_group,
    supervisor_lock,
)
from factory.isolated_runs.probe_deadline import RESOURCE_VALIDITY, bounded_call
from factory.runtime.workflow_core import Invalid, atomic_json, require

SOCKET = "worker-groups.sock"
_MAX_REQUEST = 32 * 1024
_CGROUP_MOUNT = Path("/sys/fs/cgroup")


def _require_private_directory(directory: Path, uid: int) -> None:
    info = directory.lstat()
    require(
        stat.S_ISDIR(info.st_mode) and info.st_uid == uid and info.st_mode & 0o077 == 0,
        "Container worker exchange directory is not private",
    )


class GroupRequest(Record):
    action: Literal["hello", "prepare", "join", "stop", "release", "verify-uncreated"]
    scope: WorkerScope
    attempt: Attempt | None = None
    identity: str | None = None


def _cgroup(pid: int) -> Path:
    lines = Path(f"/proc/{pid}/cgroup").read_text(encoding="ascii").splitlines()
    require(len(lines) == 1 and lines[0].startswith("0::/"), "Expected one cgroup v2 identity")
    return _CGROUP_MOUNT / lines[0][4:]


def _scope(resource: Container, uid: int) -> Path:
    require(resource.running and resource.init_pid > 0, "Docker init process is unavailable")
    root = _cgroup(resource.init_pid)
    delegated = _CGROUP_MOUNT / "user.slice" / f"user-{uid}.slice" / f"user@{uid}.service"
    require(
        root.name == f"docker-{resource.id}.scope"
        and root.resolve(strict=True) == root
        and root.is_relative_to(delegated)
        and root.stat().st_uid == uid
        and (root / "cgroup.procs").stat().st_uid == uid,
        "Docker container cgroup is outside the rootless Control boundary",
    )
    return root


def _peer(connection: socket.socket) -> tuple[int, int]:
    option = getattr(socket, "SO_PEERCRED", None)
    require(isinstance(option, int), "Linux socket peer credentials are unavailable")
    assert isinstance(option, int)
    size = struct.calcsize("3i")
    pid, uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, option, size))
    return pid, uid


def _worker_uid(init_pid: int, own_uid: int) -> int:
    lines = Path(f"/proc/{init_pid}/uid_map").read_text(encoding="ascii").splitlines()
    for line in lines:
        low, mapped, count = map(int, line.split())
        if low <= 1001 < low + count:
            worker_uid = mapped + 1001 - low
            require(worker_uid != own_uid and worker_uid > 0, "Worker UID is not isolated")
            return worker_uid
    raise ValueError("Docker worker UID is not mapped")


class DockerWorkerGroups:
    sandbox_inspect: Callable[[], Container] | None = None

    def __init__(
        self,
        engine: DockerAdapter,
        registry: Registry,
        scope: WorkerScope,
        resource: Container,
        socket_directory: Path,
        receipts: Path,
        *,
        sandbox_inspect: Callable[[], Container] | None = None,
    ):
        uid = os.geteuid()
        require(uid > 0, "Docker worker groups require rootless Control")
        self.engine, self.registry, self.scope = engine, registry, scope
        self.sandbox_inspect = sandbox_inspect
        self.container_id = resource.id
        self.image_id = resource.image_id
        self.runtime_sha256 = resource.runtime_sha256
        if self.runtime_sha256 is not None:
            require(
                sandbox_inspect is None
                and resource.run_id == scope.address.run_id
                and resource.id == scope.resource_id
                and resource.project_id == scope.address.factory_id
                and resource.start_attempt_id == scope.start_attempt_id,
                "Detached Docker runtime belongs to another worker start",
            )
        self.uid = uid
        self.init_pid = resource.init_pid
        self.cgroup = _scope(resource, uid)
        self.worker_uid = _worker_uid(resource.init_pid, uid)
        self.cgroup_identity = group_identity(self.cgroup)
        self.pid_namespace = Path(f"/proc/{self.init_pid}/ns/pid").stat().st_ino
        self.receipts = receipts
        self.receipts.mkdir(mode=0o700, exist_ok=True)
        self.path = socket_directory / SOCKET
        self._verify_directory(socket_directory)
        self._verify_directory(receipts)
        _atomic_receipt(
            receipts / "container.json",
            {
                "scope": scope.model_dump(mode="json"),
                "init_pid": self.init_pid,
                "pid_namespace": self.pid_namespace,
                "cgroup_identity": self.cgroup_identity,
                **({"container_id": resource.id} if sandbox_inspect is not None else {}),
            },
        )
        if self.path.exists() or self.path.is_symlink():
            info = self.path.lstat()
            require(info.st_uid == uid and stat.S_ISSOCK(info.st_mode), "Foreign worker socket")
            # Caller holds the per-project service lock.
            self.path.unlink()
        controller = self
        control_context = copy_context()

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                self.request.settimeout(35)
                try:
                    pid, peer_uid = _peer(self.request)
                    payload = self.rfile.readline(_MAX_REQUEST + 1)
                    require(
                        len(payload) <= _MAX_REQUEST and payload.endswith(b"\n"),
                        "Invalid group request",
                    )
                    request = GroupRequest.model_validate_json(payload)
                    try:
                        # Carry the project's context, but start each provider check on its own
                        # clock. The Host probe that rebound this socket may have ended long ago.
                        result = control_context.copy().run(
                            bounded_call,
                            RESOURCE_VALIDITY,
                            partial(controller.apply, pid, peer_uid, request),
                        )
                    except (OSError, ValueError) as exc:
                        if (
                            controller.runtime_sha256 is not None
                            and peer_uid == controller.uid
                            and request.scope == controller.scope
                        ):
                            with suppress(OSError, ValueError):
                                controller._record_rejection(request, exc)
                        raise
                    reply = {"ok": True, "result": result}
                except OSError, ValueError:
                    reply = {
                        "ok": False,
                        "error": "Docker worker group request is unknown or rejected",
                    }
                self.wfile.write(json.dumps(reply).encode() + b"\n")

        directory_fd = os.open(socket_directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            # The socket API has a fixed pathname limit. The mounted directory inode is stable.
            bind_path = f"/proc/self/fd/{directory_fd}/{SOCKET}"
            self.server = socketserver.ThreadingUnixStreamServer(bind_path, Handler)
        finally:
            os.close(directory_fd)
        self.path.chmod(0o600)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def _verify_directory(self, directory: Path) -> None:
        _require_private_directory(directory, self.uid)

    def _record_rejection(self, request: GroupRequest, error: OSError | ValueError) -> None:
        """Keep a bounded operator-only reason without exposing it on the worker socket."""
        self._verify_directory(self.receipts)
        atomic_json(
            self.receipts / "last-rejection.json",
            {
                "action": request.action,
                "dispatch_id": request.attempt.dispatch_id if request.attempt else None,
                "error": type(error).__name__,
                "errno": error.errno if isinstance(error, OSError) else None,
                "reason": str(error)[:240] if type(error) in {Invalid, ValueError} else None,
                "frames": [
                    [frame.name, frame.lineno]
                    for frame in extract_tb(error.__traceback__, limit=-4)
                ],
            },
        )

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.path.unlink(missing_ok=True)

    def _same_container(self) -> None:
        resource = (
            self.sandbox_inspect()
            if self.sandbox_inspect is not None
            else self.engine.inspect(self.scope.address.run_id, self.scope.resource_id)
        )
        require(
            resource is not None
            and resource.id == self.container_id
            and resource.init_pid == self.init_pid
            and resource.image_id == self.image_id
            and resource.runtime_sha256 == self.runtime_sha256,
            "Container identity or init process changed",
        )
        assert resource is not None
        require(
            _scope(resource, self.uid) == self.cgroup
            and group_identity(self.cgroup) == self.cgroup_identity
            and Path(f"/proc/{self.init_pid}/ns/pid").stat().st_ino == self.pid_namespace,
            "Docker process or cgroup identity changed",
        )

    def record_sandbox_lease(self, ticket: WorkerTicket, lease: Lease) -> None:
        require(
            self.sandbox_inspect is not None and ticket == worker_ticket(self.scope, lease),
            "OpenSandbox worker lease differs from its ticket",
        )
        leases = self.receipts / "leases"
        leases.mkdir(mode=0o700, exist_ok=True)
        self._verify_directory(leases)
        _atomic_receipt(leases / f"{lease.dispatch}.request", lease.model_dump(mode="json"))

    def _bound_node(self, ticket: WorkerTicket, node_id: str) -> str:
        flags = os.O_RDONLY | os.O_NOFOLLOW
        directory = self.receipts if self.sandbox_inspect is not None else self.path.parent
        leases = os.open(directory / "leases", flags | os.O_DIRECTORY)
        try:
            info = os.fstat(leases)
            require(
                info.st_uid == self.uid and info.st_mode & 0o077 == 0,
                "Docker worker lease directory is not private",
            )
            request = os.open(f"{ticket.dispatch_id}.request", flags | os.O_NONBLOCK, dir_fd=leases)
            try:
                info = os.fstat(request)
                require(
                    stat.S_ISREG(info.st_mode)
                    and info.st_uid == self.uid
                    and info.st_nlink == 1
                    and info.st_mode & 0o077 == 0,
                    "Docker worker lease file is not private",
                )
                with os.fdopen(request, "rb", closefd=False) as source:
                    lease = Lease.model_validate_json(source.read())
            finally:
                os.close(request)
        finally:
            os.close(leases)
        require(
            worker_ticket(self.scope, lease) == ticket,
            "Docker worker lease differs from its ticket",
        )
        return (
            review_transport_node(lease.review_id, node_id)
            if lease.review_id is not None
            else node_id
        )

    def apply(self, pid: int, uid: int, request: GroupRequest) -> dict[str, object]:
        require(
            uid == self.uid and pid > 0 and request.scope == self.scope, "Wrong worker group peer"
        )
        self._same_container()
        attempt = request.attempt
        if attempt is not None:
            attempt.validate()
        parent = _cgroup(pid)
        expected_group = self.cgroup / attempt.dispatch_id if attempt is not None else None
        require(
            Path(f"/proc/{pid}/ns/pid").stat().st_ino == self.pid_namespace
            and (
                parent == self.cgroup
                or (
                    request.action == "join"
                    and expected_group is not None
                    and parent == expected_group
                )
            ),
            "Worker group peer is outside its Docker container",
        )
        run = self.registry.get(self.scope.address.run_id)
        require(
            run.reserved
            and run.resource_id == self.scope.resource_id
            and run.start_attempt_id == self.scope.start_attempt_id,
            "Docker worker group has a stale run binding",
        )
        if request.action == "hello":
            require(
                attempt is None and request.identity is None, "Invalid worker qualification request"
            )
            return {"ready": True}
        require(attempt is not None and attempt.run_id == run.id, "Wrong worker attempt")
        assert attempt is not None and expected_group is not None
        admission = run.worker_admissions.get(attempt.dispatch_id)
        require(
            admission is not None
            and admission.ticket.scope == self.scope
            and admission.ticket.dispatch_id == attempt.dispatch_id,
            "Worker has no matching ticket",
        )
        assert admission is not None
        binding = admission.binding
        if binding is not None:
            require(
                (binding.handle, binding.generation) == (attempt.handle, attempt.generation)
                and self._bound_node(admission.ticket, binding.node_id) == attempt.node_id,
                "Worker group differs from the confirmed worker attempt",
            )
        if request.action in {"prepare", "join"}:
            self.registry.check_worker_grant(admission.ticket)
        if request.action == "prepare":
            require(request.identity is None, "Worker preparation has an unexpected identity")
            return {
                "identity": prepare_group(
                    self.cgroup, self.receipts, attempt, worker_uid=self.worker_uid
                )
            }
        if request.action == "verify-uncreated":
            require(
                run.stop_reason is not None and binding is None and request.identity is None,
                "Noncreation proof requires an exact stopped, unbound request",
            )
            return self._prove_uncreated(expected_group, attempt)
        identity = request.identity
        require(identity is not None, "Worker group request needs its confirmed identity")
        assert identity is not None
        with supervisor_lock(self.receipts):
            return self._apply_group(request.action, expected_group, attempt, identity, pid)

    def _prove_uncreated(self, group: Path, attempt: Attempt) -> dict[str, object]:
        dispatch = attempt.dispatch_id
        with supervisor_lock(self.receipts):
            require(
                not any(
                    item.exists() or item.is_symlink()
                    for item in (
                        group,
                        self.receipts / "active.json",
                        self.receipts / f"{dispatch}.group.json",
                    )
                ),
                "Worker group creation outcome is unconfirmed",
            )
            proof = _atomic_receipt(
                self.receipts / f"{dispatch}.sealed.json",
                {
                    "attempt": asdict(attempt),
                    "scope": self.scope.model_dump(mode="json"),
                    "container_cgroup": self.cgroup_identity,
                    "status": "not_created",
                },
            )
        return {"proof_id": proof, "kind": "not_created"}

    def _apply_group(
        self,
        action: Literal["join", "stop", "release"],
        group: Path,
        attempt: Attempt,
        identity: str,
        pid: int,
    ) -> dict[str, object]:
        dispatch = attempt.dispatch_id
        active = self.receipts / "active.json"
        created = self.receipts / f"{dispatch}.group.json"
        released = self.receipts / f"{dispatch}.released.json"
        terminal: dict[str, object] = {
            "attempt": asdict(attempt),
            "group_identity": identity,
            "status": "effects_stopped",
        }
        stopped = self.receipts / f"{dispatch}.stopped.json"
        if action == "stop" and not group.exists() and released.is_file():
            require(
                not group.is_symlink()
                and not released.is_symlink()
                and not stopped.is_symlink()
                and json.loads(released.read_bytes()) == terminal,
                "Worker release changed",
            )
            payload = stopped.read_bytes()
            require(json.loads(payload) == terminal, "Worker cessation receipt changed")
            return {"proof_id": sha256(payload).hexdigest()}
        if action == "release" and released.is_file():
            require(json.loads(released.read_bytes()) == terminal, "Worker release changed")
            if not group.exists():
                if active.is_file() and json.loads(active.read_bytes()) == _session(attempt):
                    active.unlink()
                return {"released": True}
        require(
            json.loads(active.read_bytes()) == _session(attempt)
            and json.loads(created.read_bytes())
            == {"session": _session(attempt), "identity": identity}
            and group_identity(group) == identity,
            "Docker worker cgroup identity changed",
        )
        sealed = self.receipts / f"{dispatch}.sealed.json"
        if action == "join":
            require(not sealed.exists(), "Worker cgroup is sealed")
            pidfd_open = getattr(os, "pidfd_open", None)
            pidfd_signal = getattr(signal, "pidfd_send_signal", None)
            require(
                callable(pidfd_open) and callable(pidfd_signal), "Worker join requires Linux pidfd"
            )
            open_peer = cast(Callable[[int], int], pidfd_open)
            check_peer = cast(Callable[[int, int], None], pidfd_signal)
            descriptor = open_peer(pid)
            try:
                require(_cgroup(pid) in {self.cgroup, group}, "Worker launcher cgroup changed")
                check_peer(descriptor, 0)
                (group / "cgroup.procs").write_text(str(pid), encoding="ascii")
                check_peer(descriptor, 0)
                require(_cgroup(pid) == group, "Worker launcher did not join its attempt cgroup")
            finally:
                os.close(descriptor)
            return {"identity": identity}
        if action == "stop":
            _atomic_receipt(sealed, {"attempt": asdict(attempt), "group_identity": identity})
            return {"proof_id": stop_group(group, identity, attempt, stopped, timeout=30)}
        require(
            json.loads(stopped.read_bytes()) == terminal, "Worker release lacks verified cessation"
        )
        _atomic_receipt(released, terminal)
        group.rmdir()
        active.unlink()
        return {"released": True}
