"""Linux worker boundary primitives for the qualified managed Worktree pilot.

The caller must enter the attempt cgroup and drop to its dedicated worker UID
before installing this filter.  This module does not itself attest cessation.
"""

import ctypes
import errno
import json
import os
import re
import select
import shutil
import socket
import socketserver
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Generator, Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from pathlib import Path
from traceback import extract_tb
from typing import BinaryIO

_DENIED = (
    "sendmsg",
    "sendmmsg",
    "io_uring_setup",
    "pidfd_getfd",
    "ptrace",
    "process_vm_writev",
)

_OPENCODE_SHA256 = "c577783eacf7d1e66661fc7fd904b7646761497b687ff8f8f82ebe4f2f3ea425"
_CODEX_ACP_SHA256 = "fad029f0229c40d5e471bdc011045fa28db80afcd41ff919dbf052a2768ce3cc"
_CODEX_SHA256 = "84ca8a7c07da3efff57c517d4e7936b73c6297d6be744c2281acebcd48de82f8"
_CODEX_ACP_LOCK_SHA256 = "ccaadc6b902260d200543524fce658edc290dfaa1b0776b481aa431f7a605437"
_DOCKER_GROUPS_SOCKET = Path("/factory-run/worker-groups.sock")
_SANDBOX_GROUPS_SOCKET = Path("/run/overfactory-groups/worker-groups.sock")
_DOCKER_SUPERVISOR_SOCKET = Path("/run/overfactory/supervisor.sock")
DOCKER_WORKER_ID = 1001
_LAUNCHER_REFUSED = 126
_REVIEW_TOOL_SLOTS = {
    "managed-review-decision": ("judge", "decision-submit"),
    "reviewer-main": ("reviewer", "submit"),
    "managed-review-qa": ("judge", "finish"),
}


def supervised_effort_option(connection: str) -> str:
    return "reasoning_effort" if connection == "codex-pilot" else "effort"


@dataclass(frozen=True)
class Attempt:
    """The immutable address of one worker session generation."""

    run_id: str
    node_id: str
    dispatch_id: str
    operation_key: str
    handle: str
    generation: int

    def validate(self) -> None:
        if not (
            re.fullmatch(r"run-[0-9a-f]{12}", self.run_id)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", self.node_id)
            and re.fullmatch(r"[0-9a-f]{32}", self.dispatch_id)
            and re.fullmatch(r"[0-9a-f]{64}", self.operation_key)
            and isinstance(self.handle, str)
            and self.handle
            and type(self.generation) is int
            and self.generation >= 0
        ):
            raise ValueError("Invalid worker attempt address")


@dataclass(frozen=True)
class ReviewToolBinding:
    """Bind Review requests to one role and dispatch."""

    review_id: str
    node: str
    role: str
    dispatch: str
    handle: str

    @property
    def actions(self) -> list[str]:
        return ["submit_review", "read_test"] if self.node == "reviewer-main" else ["submit_review"]

    @property
    def submission(self) -> str:
        slot = _REVIEW_TOOL_SLOTS.get(self.node)
        if slot is None or slot[0] != self.role:
            raise ValueError("Invalid Review tool role")
        return slot[1]

    def validate(self, transport_node: str, dispatch: str) -> None:
        slot = _REVIEW_TOOL_SLOTS.get(self.node)
        if (
            not re.fullmatch(r"code-review-[0-9a-f]{28}", self.review_id)
            or "review-" + _string_graph_key(self.review_id, self.node)[:24] != transport_node
            or self.dispatch != dispatch
            or not re.fullmatch(rf"run-[0-9a-f]{{12}}-{transport_node}-e[0-9]+", self.handle)
            or slot is None
            or slot[0] != self.role
        ):
            raise ValueError("Review tool belongs to another assignment")


@dataclass(frozen=True)
class PilotConfig:
    """Administrator-pinned configuration for one isolated Linux pilot."""

    cgroup_root: str
    control: str
    socket: str
    report_socket: str
    handoff: str
    controller: str
    home: str
    boot_id: str
    host_ipc_inode: int
    supervisor_sha256: str
    python_sha256: str
    acpx: str
    acpx_sha256: str
    node: str
    node_sha256: str
    registry_sha256: str
    model: str
    effort: str
    operator_uid: int
    operator_gid: int
    worker_uid: int
    worker_gid: int
    factory_tool_enabled: bool = False
    connection: str = "opencode"
    opencode: str | None = None
    opencode_sha256: str | None = None
    codex_acp: str | None = None
    codex_acp_sha256: str | None = None
    codex_acp_lock: str | None = None
    codex: str | None = None
    codex_sha256: str | None = None
    codex_auth_file: str | None = None
    image_backend: str | None = None
    image_backend_sha256: str | None = None
    docker_scope: dict[str, object] | None = None
    shared_checkout: bool = False
    sandbox_worker_groups: bool = False

    @property
    def group_socket(self) -> Path:
        return _SANDBOX_GROUPS_SOCKET if self.sandbox_worker_groups else _DOCKER_GROUPS_SOCKET

    def validate(self) -> None:
        if (
            min(self.worker_uid, self.worker_gid) <= 0
            or (
                self.docker_scope is None
                and min(self.operator_uid, self.operator_gid, self.host_ipc_inode) <= 0
            )
            or (
                self.docker_scope is not None
                and (self.operator_uid != 0 or self.operator_gid != 0 or os.geteuid() != 0)
            )
            or self.operator_uid == self.worker_uid
            or (self.docker_scope is None and self.operator_uid == os.geteuid())
            or self.worker_uid == os.geteuid()
            or type(self.factory_tool_enabled) is not bool
            or type(self.shared_checkout) is not bool
            or type(self.sandbox_worker_groups) is not bool
            or (self.sandbox_worker_groups and self.docker_scope is None)
            or (self.shared_checkout and self.docker_scope is not None)
            or (self.factory_tool_enabled and self.connection not in {"codex-pilot", "image-acp"})
            or (
                self.connection != "image-acp"
                and (
                    self.acpx_sha256
                    != "cd1424160cc08eee0a62ecc835c88c86905672bb55558c4057d7061254932de7"
                    or self.node_sha256
                    != "1c6d564647e74cc38562d7d7b163a7bd81261a67a2adbe2b535129f0b560a7a4"
                )
            )
        ):
            raise ValueError("Invalid dedicated pilot identities or model")
        for value in (
            self.cgroup_root,
            self.control,
            self.socket,
            self.report_socket,
            self.handoff,
            self.controller,
            self.home,
        ):
            if not Path(value).is_absolute():
                raise ValueError("Pilot paths must be absolute")
        self.require_qualified_model()
        for name, expected in (
            (str(Path(__file__).resolve()), self.supervisor_sha256),
            (str(Path(sys.executable).resolve()), self.python_sha256),
            (self.acpx, self.acpx_sha256),
            (self.node, self.node_sha256),
            *self.backend_files(),
        ):
            self._protected_file(Path(name), expected)
        home = Path(self.home)
        home_info = home.stat()
        if (
            home.is_symlink()
            or not home.is_dir()
            or home_info.st_uid != self.worker_uid
            or home_info.st_mode & 0o077
        ):
            raise ValueError("Pilot HOME is not private to the worker")

    def require_qualified_model(self) -> None:
        route = self.connection, self.model, self.effort
        if route == ("opencode", "openrouter/deepseek/deepseek-v4.1-flash-1214", "max"):
            return
        if self.connection == "codex-pilot" and (
            self.docker_scope is not None or route[1:] == ("gpt-6.2-sol", "medium")
        ):
            return
        if (
            self.connection == "image-acp"
            and self.docker_scope is not None
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./:-]{0,127}", self.model)
            and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", self.effort)
        ):
            return
        raise ValueError("Invalid pinned Linux pilot model or effort")

    def backend_files(self) -> tuple[tuple[str, str], ...]:
        codex_fields = (
            self.codex_acp,
            self.codex_acp_sha256,
            self.codex_acp_lock,
            self.codex,
            self.codex_sha256,
            self.codex_auth_file,
        )
        if self.connection == "image-acp" and (
            self.image_backend is not None
            and self.image_backend_sha256 is not None
            and self.opencode is None
            and self.opencode_sha256 is None
            and all(field is None for field in codex_fields)
        ):
            return ((self.image_backend, self.image_backend_sha256),)
        if self.connection == "opencode" and (
            self.opencode is not None
            and self.opencode_sha256 == _OPENCODE_SHA256
            and all(field is None for field in codex_fields)
        ):
            return ((self.opencode, _OPENCODE_SHA256),)
        if self.connection == "codex-pilot" and (
            self.opencode is None
            and self.opencode_sha256 is None
            and self.codex_auth_file is not None
            and Path(self.codex_auth_file).is_absolute()
            and self.codex_acp is not None
            and self.codex is not None
            and self.codex_acp_lock is not None
            and self.codex_acp_sha256 == _CODEX_ACP_SHA256
            and self.codex_sha256 == _CODEX_SHA256
        ):
            return (
                (self.codex_acp, _CODEX_ACP_SHA256),
                (self.codex, _CODEX_SHA256),
                (self.codex_acp_lock, _CODEX_ACP_LOCK_SHA256),
            )
        raise ValueError("Invalid pinned Linux pilot backend")

    def backend_argv(self) -> list[str]:
        executable = self.backend_files()[0][0]
        if self.connection == "image-acp":
            return [executable]
        return [executable, "acp"] if self.connection == "opencode" else [self.node, executable]

    @property
    def effort_option(self) -> str:
        return supervised_effort_option(self.connection)

    def _protected_file(self, path: Path, expected: str) -> None:
        if (
            not path.is_absolute()
            or path.resolve() != path
            or not re.fullmatch(r"[0-9a-f]{64}", expected)
            or not path.is_file()
            or sha256(path.read_bytes()).hexdigest() != expected
        ):
            raise ValueError("Pinned pilot executable or registry differs")
        for part in (path, *path.parents):
            info = part.stat()
            sticky_root_directory = (
                part.is_dir() and info.st_uid == 0 and bool(info.st_mode & 0o1000)
            )
            if info.st_uid not in {0, self.operator_uid, os.geteuid()} or (
                info.st_mode & 0o022 and not sticky_root_directory
            ):
                raise ValueError("Pinned pilot path is writable by an untrusted identity")

    def workspace_for(self, attempt: Attempt) -> Path:
        workspace = self._checkout_for(attempt)
        self.require_registry(workspace)
        return workspace

    def _checkout_for(self, attempt: Attempt) -> Path:
        attempt.validate()
        controller = Path(self.controller)
        docker = self.docker_scope is not None
        workspace = (
            controller
            if docker or self.shared_checkout
            else controller.with_name(f"{controller.name}-factory-{attempt.run_id}")
        )
        marker = workspace / ".git"
        if self.shared_checkout:
            validate_shared_checkout(workspace, self.operator_uid)
        if (
            workspace.is_symlink()
            or marker.is_symlink()
            or (not marker.is_dir() if docker or self.shared_checkout else not marker.is_file())
        ):
            raise ValueError("Pilot workspace is not a managed Git checkout")
        marker_info = marker.stat()
        controller_info = controller.stat()
        if (
            marker_info.st_uid != self.operator_uid
            or marker_info.st_mode & 0o022
            or controller.is_symlink()
            or controller_info.st_uid != self.operator_uid
            or controller_info.st_mode & 0o022
        ):
            raise ValueError("Pilot Git ownership is not protected")

        def git(root: Path, *args: str) -> str:
            result = subprocess.run(
                ["/usr/bin/git", "-c", f"safe.directory={root}", "-C", str(root), *args],
                env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1"},
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            return result.stdout.strip()

        if (
            Path(git(workspace, "rev-parse", "--show-toplevel")) != workspace
            or (
                not self.shared_checkout
                and git(workspace, "branch", "--show-current")
                != f"worktree/factory-{attempt.run_id}"
            )
            or (
                self.shared_checkout
                and Path(git(workspace, "rev-parse", "--absolute-git-dir")) != marker
            )
            or (
                not docker
                and (
                    Path(git(workspace, "rev-parse", "--path-format=absolute", "--git-common-dir"))
                    != Path(
                        git(controller, "rev-parse", "--path-format=absolute", "--git-common-dir")
                    )
                )
            )
        ):
            raise ValueError("Pilot workspace ownership differs")
        return workspace

    def require_registry(self, workspace: Path) -> None:
        registry_path = workspace / ".acpxrc.json"
        self._protected_file(registry_path, self.registry_sha256)
        registry = json.loads(registry_path.read_bytes())
        if registry.get("agents", {}).get(self.connection) != {"argv": self.backend_argv()}:
            raise ValueError("Pilot registry does not select the pinned ACP backend")


def validate_shared_checkout(
    root: Path, owner_uid: int, *, private: tuple[Path, Path] | None = None
) -> None:
    memory, diagnostics = private or (root / ".factory/memory", root / ".factory/diagnostics")
    for path, forbidden in (
        (root, 0o022),
        (root / ".git", 0o022),
        (root / ".factory", 0o022),
        (memory, 0o077),
        (diagnostics, 0o077),
    ):
        try:
            info = path.lstat()
        except FileNotFoundError:
            raise ValueError(f"Shared checkout requires protected directory {path}") from None
        if (
            path.resolve() != path
            or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != owner_uid
            or info.st_mode & forbidden
        ):
            raise ValueError(f"Shared checkout requires protected directory {path}")
    for name in (".factory/.env", ".factory/hosts.local.yaml"):
        try:
            info = (root / name).lstat()
        except FileNotFoundError:
            continue
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != owner_uid
            or info.st_mode & 0o077
            or info.st_nlink != 1
        ):
            raise ValueError(f"Shared checkout requires protected file {name}")


def group_identity(group: Path) -> str:
    """Identify the exact cgroup incarnation, including the current boot."""
    if group.is_symlink() or not group.is_dir():
        raise ValueError("Worker cgroup is absent or replaced")
    if not _is_cgroup_v2(group):
        raise ValueError("Worker group is not on cgroup v2")
    boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    info = group.stat()
    return f"{boot}:{info.st_dev}:{info.st_ino}"


def _is_cgroup_v2(path: Path) -> bool:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.statfs.argtypes = [ctypes.c_char_p, ctypes.c_void_p]
    libc.statfs.restype = ctypes.c_int
    result = ctypes.create_string_buffer(256)
    if libc.statfs(os.fsencode(path), result):
        raise OSError(ctypes.get_errno(), "Cannot inspect worker cgroup filesystem")
    return ctypes.c_long.from_buffer(result).value == 0x63677270  # CGROUP2_SUPER_MAGIC


def _atomic_receipt(path: Path, value: dict[str, object]) -> str:
    """Commit a receipt before the owner releases its cgroup."""
    payload = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    descriptor, temporary = tempfile.mkstemp(prefix=".receipt-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path, follow_symlinks=False)
        except FileExistsError:
            if path.is_symlink() or path.read_bytes() != payload:
                raise ValueError("Worker cessation receipt conflicts") from None
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return sha256(payload).hexdigest()


@contextmanager
def supervisor_lock(control: Path) -> Iterator[None]:
    """Serialize launches and sealing across supervisor processes and restarts."""
    import fcntl

    info = control.stat()
    if (
        control.is_symlink()
        or not control.is_dir()
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
    ):
        raise ValueError("Supervisor control directory is not private")
    descriptor = os.open(control / "supervisor.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def _session(attempt: Attempt) -> dict[str, object]:
    return {
        "run_id": attempt.run_id,
        "node_id": attempt.node_id,
        "dispatch_id": attempt.dispatch_id,
        "handle": attempt.handle,
        "generation": attempt.generation,
    }


def _validate_worker_root(root: Path, worker_uid: int) -> None:
    if (
        worker_uid <= 0
        or worker_uid == os.geteuid()
        or root.is_symlink()
        or not root.is_dir()
        or root.stat().st_uid != os.geteuid()
        or root.stat().st_mode & 0o022
        or not _is_cgroup_v2(root)
    ):
        raise ValueError("Invalid dedicated worker or cgroup root")


def prepare_group(root: Path, control: Path, attempt: Attempt, *, worker_uid: int) -> str:
    """Create at most one durable worker group for the dedicated pilot UID.

    An interrupted creation without its durable identity is unknown and is not
    retried as a fresh group. The caller must own the delegated cgroup root.
    """
    attempt.validate()
    _validate_worker_root(root, worker_uid)
    group = root / attempt.dispatch_id
    intent = control / "active.json"
    created = control / f"{attempt.dispatch_id}.group.json"
    session = _session(attempt)
    with supervisor_lock(control):
        if any(
            os.path.lexists(control / f"{attempt.dispatch_id}.{suffix}.json")
            for suffix in ("sealed", "stopped")
        ):
            raise ValueError("Worker group is sealed")
        if intent.exists():
            if intent.is_symlink() or json.loads(intent.read_bytes()) != session:
                raise ValueError("Another worker attempt owns the dedicated UID")
            if not created.is_file() or created.is_symlink():
                raise ValueError("Worker group creation outcome is unknown")
            saved = json.loads(created.read_bytes())
            if saved.get("session") != session or saved.get("identity") != group_identity(group):
                raise ValueError("Worker group identity changed")
            return str(saved["identity"])
        _atomic_receipt(intent, session)
        if group.exists() or group.is_symlink():
            raise ValueError("Worker group already exists without its identity")
        group.mkdir(mode=0o755)
        info = group.stat()
        procs = (group / "cgroup.procs").stat()
        if (
            info.st_uid != os.geteuid()
            or procs.st_uid != os.geteuid()
            or info.st_mode & 0o022
            or procs.st_mode & 0o022
        ):
            raise ValueError("Worker can modify its cgroup ownership")
        identity = group_identity(group)
        _atomic_receipt(created, {"session": session, "identity": identity})
        return identity


def _failed_before_launch(control: Path, attempt: Attempt, step: str) -> bool:
    prefix = f"{attempt.dispatch_id}.{attempt.operation_key}.{step}"
    intent = control / f"{prefix}.intent.json"
    failed = control / f"{prefix}.failed.json"
    return (
        not intent.exists()
        and not intent.is_symlink()
        and failed.is_file()
        and not failed.is_symlink()
        and json.loads(failed.read_bytes()) == {"attempt": asdict(attempt), "step": step}
    )


def _no_launch_evidence(control: Path, attempt: Attempt) -> bool:
    return not any(
        path
        for suffix in ("intent", "filter", "launcher-exited")
        for path in control.glob(f"{attempt.dispatch_id}.*.{suffix}.json")
    )


def _launcher_refusal(operation: dict[str, object]) -> dict[str, object]:
    return {**operation, "status": "launcher_exited_before_filter", "exit_code": _LAUNCHER_REFUSED}


def _initial_launcher_exited(control: Path, attempt: Attempt, identity: str) -> bool:
    """Check the dedicated supervisor's witness for the first local launcher."""
    prefix = f"{attempt.dispatch_id}.{attempt.operation_key}.create"
    witness = control / f"{prefix}.launcher-exited.json"
    intent = control / f"{prefix}.intent.json"
    operation: dict[str, object] = {"attempt": asdict(attempt), "group_identity": identity}
    return (
        witness.is_file()
        and not witness.is_symlink()
        and intent.is_file()
        and not intent.is_symlink()
        and not os.path.lexists(control / f"{prefix}.result.json")
        and set(control.glob(f"{attempt.dispatch_id}.*.intent.json")) == {intent}
        and not any(control.glob(f"{attempt.dispatch_id}.*.filter.json"))
        and json.loads(intent.read_bytes()) == operation
        and json.loads(witness.read_bytes()) == _launcher_refusal(operation)
    )


def _launch_allows_sealing(
    control: Path, attempt: Attempt, identity: str, step: str, *, local: bool
) -> bool:
    prefix = f"{attempt.dispatch_id}.{attempt.operation_key}.{step}"
    filtered = control / f"{prefix}.filter.json"
    witness = control / f"{prefix}.launcher-exited.json"
    if os.path.lexists(witness):
        return local and step == "create" and _initial_launcher_exited(control, attempt, identity)
    if os.path.lexists(filtered):
        return (
            filtered.is_file()
            and not filtered.is_symlink()
            and json.loads(filtered.read_bytes())
            == {"attempt": asdict(attempt), "group_identity": identity, "status": "filter_loaded"}
        )
    return _failed_before_launch(control, attempt, step) or _no_launch_evidence(control, attempt)


def _bound_before_prompt(control: Path, attempt: Attempt, identity: str) -> bool:
    create = replace(attempt, operation_key=_create_operation_key(attempt))
    filtered = control / f"{attempt.dispatch_id}.{create.operation_key}.create.filter.json"
    return (
        filtered.is_file()
        and not filtered.is_symlink()
        and json.loads(filtered.read_bytes())
        == {"attempt": asdict(create), "group_identity": identity, "status": "filter_loaded"}
        and not any(control.glob(f"{attempt.dispatch_id}.*.prompt.*.json"))
    )


def seal_and_stop(
    root: Path,
    control: Path,
    attempt: Attempt,
    identity: str,
    *,
    step: str,
    timeout: float,
    docker_scope: dict[str, object] | None = None,
    group_socket: Path = _DOCKER_GROUPS_SOCKET,
    before_prompt: bool = False,
) -> str:
    """Prevent future starts, then stop and persist the bound receipt."""
    attempt.validate()
    if step not in {"create", "prompt"}:
        raise ValueError("Invalid worker terminal operation")
    session = _session(attempt)
    with supervisor_lock(control):
        receipt = control / f"{attempt.dispatch_id}.stopped.json"
        if not (receipt.exists() or receipt.is_symlink()):
            active = control / "active.json"
            created = control / f"{attempt.dispatch_id}.group.json"
            if (
                active.is_symlink()
                or created.is_symlink()
                or json.loads(active.read_bytes()) != session
                or json.loads(created.read_bytes()) != {"session": session, "identity": identity}
                or not (
                    _launch_allows_sealing(
                        control, attempt, identity, step, local=docker_scope is None
                    )
                    or (
                        before_prompt
                        and docker_scope is not None
                        and step == "prompt"
                        and _bound_before_prompt(control, attempt, identity)
                    )
                )
            ):
                raise ValueError("Worker group binding differs")
            sealed = control / f"{attempt.dispatch_id}.sealed.json"
            _atomic_receipt(sealed, {"attempt": asdict(attempt), "group_identity": identity})
        if docker_scope is not None:
            if receipt.is_file() and not receipt.is_symlink():
                return str(_cessation_receipt(control, attempt)["proof_id"])
            result = _docker_group_request(
                docker_scope, "stop", attempt, identity, socket_path=group_socket
            )
            terminal: dict[str, object] = {
                "attempt": asdict(attempt),
                "group_identity": identity,
                "status": "effects_stopped",
            }
            proof = sha256(
                json.dumps(terminal, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            if result != {"proof_id": proof}:
                raise ValueError("Docker worker cessation receipt differs")
            return _atomic_receipt(receipt, terminal)
        return stop_group(
            root / attempt.dispatch_id,
            identity,
            attempt,
            receipt,
            timeout=timeout,
        )


def release_group(
    root: Path,
    control: Path,
    attempt: Attempt,
    *,
    worker_uid: int,
    worker_gid: int,
    home: Path,
    handoff: Path,
    docker_scope: dict[str, object] | None = None,
    group_socket: Path = _DOCKER_GROUPS_SOCKET,
) -> None:
    """Release only an already stopped, durably receipted pilot attempt."""
    attempt.validate()
    with supervisor_lock(control):
        receipt = control / f"{attempt.dispatch_id}.stopped.json"
        if receipt.is_symlink():
            raise ValueError("Invalid cessation receipt")
        record = json.loads(receipt.read_bytes())
        if docker_scope is not None and record.get("status") == "not_created":
            if record.get("attempt") != asdict(attempt) or not isinstance(
                record.get("proof_id"), str
            ):
                raise ValueError("Noncreation proof belongs to another worker")
            _release_uncreated(control, attempt, record)
            return
        if record.get("attempt") != asdict(attempt) or record.get("status") != "effects_stopped":
            raise ValueError("Release does not match the stopped attempt")
        active = control / "active.json"
        released = control / f"{attempt.dispatch_id}.released.json"
        if active.is_symlink():
            raise ValueError("Invalid worker reservation")
        if released.exists():
            if released.is_symlink() or json.loads(released.read_bytes()) != record:
                raise ValueError("Worker release conflicts")
            if not active.exists() or json.loads(active.read_bytes()) != _session(attempt):
                return
        elif json.loads(active.read_bytes()) != _session(attempt):
            raise ValueError("Worker reservation differs")
        cleanup = subprocess.run(
            [
                sys.executable,
                "-I",
                str(Path(__file__).resolve()),
                "--cleanup",
                str(worker_uid),
                str(worker_gid),
                str(home),
                attempt.dispatch_id,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin"},
            check=False,
            timeout=30,
        )
        if cleanup.returncode:
            raise ValueError("Worker private state cleanup is unconfirmed")
        handoff_info = handoff.stat()
        if (
            handoff.is_symlink()
            or handoff_info.st_uid != os.geteuid()
            or handoff_info.st_gid != worker_gid
            or handoff_info.st_mode & 0o027
        ):
            raise ValueError("Pilot handoff directory is not protected")
        prompt = handoff / f"{attempt.dispatch_id}.{attempt.operation_key}.prompt"
        if prompt.is_symlink():
            raise ValueError("Pilot prompt is a symlink")
        prompt.unlink(missing_ok=True)
        mcp = handoff / f"{attempt.dispatch_id}.{_mcp_key()}.prompt"
        if mcp.is_symlink():
            raise ValueError("Pilot tool configuration is a symlink")
        mcp.unlink(missing_ok=True)
        handoff_fd = os.open(handoff, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(handoff_fd)
        finally:
            os.close(handoff_fd)
        if docker_scope is not None:
            if _docker_group_request(
                docker_scope,
                "release",
                attempt,
                str(record["group_identity"]),
                socket_path=group_socket,
            ) != {"released": True}:
                raise ValueError("Docker worker release is unconfirmed")
        else:
            group = root / attempt.dispatch_id
            if group.exists():
                if group_identity(group) != record["group_identity"]:
                    raise ValueError("Worker group changed before release")
                group.rmdir()
        _atomic_receipt(released, record)
        active.unlink(missing_ok=True)
        parent = os.open(control, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)


def stop_group(
    group: Path,
    identity: str,
    attempt: Attempt,
    receipt: Path,
    *,
    timeout: float,
) -> str:
    """Stop an already sealed attempt and persist its exact cessation receipt.

    The trusted supervisor must serialize this with launch, prevent new joins,
    and protect the group and receipt directory from the worker.  Failure is
    unknown; this primitive never removes the cgroup.
    """
    attempt.validate()
    if timeout <= 0:
        raise ValueError("Worker cessation timeout must be positive")
    terminal: dict[str, object] = {
        "attempt": asdict(attempt),
        "group_identity": identity,
        "status": "effects_stopped",
    }
    if receipt.exists() or receipt.is_symlink():
        if receipt.is_symlink() or json.loads(receipt.read_bytes()) != terminal:
            raise ValueError("Worker cessation receipt conflicts")
        return sha256(receipt.read_bytes()).hexdigest()
    if group_identity(group) != identity:
        raise ValueError("Worker cgroup identity differs")
    (group / "cgroup.kill").write_text("1", encoding="ascii")
    deadline = time.monotonic() + timeout
    while True:
        if group_identity(group) != identity:
            raise ValueError("Worker cgroup changed while stopping")
        events = (group / "cgroup.events").read_text(encoding="ascii").splitlines()
        if "populated 0" in events:
            break
        if time.monotonic() >= deadline:
            raise TimeoutError("Worker cgroup remains populated")
        time.sleep(0.05)
    if group_identity(group) != identity:
        raise ValueError("Worker cgroup changed after stopping")
    return _atomic_receipt(receipt, terminal)


def install_worker_filter() -> None:
    """Install the inherited deny rules before executing the pinned worker.

    Failure is terminal to the launcher. Successful return confirms the filter,
    not that the following exec or worker operation succeeded.
    """
    if os.name != "posix" or not Path("/proc/self/status").is_file():
        raise RuntimeError("Linux seccomp is required")
    status = Path("/proc/self/status").read_text(encoding="utf-8")
    if "NoNewPrivs:\t1" not in status:
        raise RuntimeError("Worker requires no_new_privs")
    seccomp = ctypes.CDLL("libseccomp.so.2")
    seccomp.seccomp_init.argtypes = [ctypes.c_uint32]
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    seccomp.seccomp_syscall_resolve_name.restype = ctypes.c_int
    seccomp.seccomp_rule_add.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    seccomp.seccomp_rule_add.restype = ctypes.c_int
    seccomp.seccomp_load.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_load.restype = ctypes.c_int
    seccomp.seccomp_release.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_release.restype = None
    context = seccomp.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW
    if not context:
        raise RuntimeError("Cannot initialize worker seccomp")
    try:
        for name in _DENIED:
            syscall = seccomp.seccomp_syscall_resolve_name(name.encode("ascii"))
            if syscall < 0 or seccomp.seccomp_rule_add(context, 0x50000 | errno.EPERM, syscall, 0):
                raise RuntimeError(f"Cannot enforce worker seccomp rule {name}")
        if seccomp.seccomp_load(context):
            raise RuntimeError("Cannot load worker seccomp")
    finally:
        seccomp.seccomp_release(context)
    sender, receiver = socket.socketpair()
    with sender, receiver:
        try:
            sender.sendmsg([b"probe"])
        except OSError as exc:
            if exc.errno != errno.EPERM:
                raise
        else:
            raise RuntimeError("Worker seccomp did not deny sendmsg")


def enter_worker(group: Path, *, uid: int, gid: int) -> None:
    """Enter an owned cgroup, drop identity, and install the worker filter.

    This is called only in a fresh trusted launcher process before any worker
    executable or worker-provided Python code is loaded.  The caller must close
    unrelated descriptors and verify the exact group and identities first.
    """
    if uid <= 0 or gid <= 0 or os.geteuid() == uid:
        raise ValueError("Worker requires a distinct nonprivileged identity")
    (group / "cgroup.procs").write_text(str(os.getpid()), encoding="ascii")
    _drop_worker_identity(uid, gid)
    install_worker_filter()


def _drop_worker_identity(uid: int, gid: int) -> None:
    if uid <= 0 or gid <= 0 or os.geteuid() == uid:
        raise ValueError("Worker requires a distinct nonprivileged identity")
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    if (os.getuid(), os.geteuid(), os.getgid(), os.getegid()) != (uid, uid, gid, gid):
        raise RuntimeError("Worker identity drop failed")
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.argtypes = [
        ctypes.c_int,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
    ]
    if libc.prctl(47, 4, 0, 0, 0):  # PR_CAP_AMBIENT, PR_CAP_AMBIENT_CLEAR_ALL
        raise OSError(ctypes.get_errno(), "Cannot clear worker ambient capabilities")

    class CapabilityHeader(ctypes.Structure):
        _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]

    class CapabilityData(ctypes.Structure):
        _fields_ = [
            ("effective", ctypes.c_uint32),
            ("permitted", ctypes.c_uint32),
            ("inheritable", ctypes.c_uint32),
        ]

    header = CapabilityHeader(0x20080522, 0)  # _LINUX_CAPABILITY_VERSION_3
    capabilities = (CapabilityData * 2)()
    libc.capset.argtypes = [ctypes.POINTER(CapabilityHeader), ctypes.POINTER(CapabilityData)]
    libc.capset.restype = ctypes.c_int
    if libc.capset(ctypes.byref(header), capabilities):
        raise OSError(ctypes.get_errno(), "Cannot clear worker capabilities")
    if libc.prctl(38, 1, 0, 0, 0):  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), "Cannot set worker no_new_privs")
    status = Path("/proc/self/status").read_text(encoding="utf-8")
    for field, expected in (("Uid", uid), ("Gid", gid)):
        line = next((line for line in status.splitlines() if line.startswith(field + ":")), "")
        if not line or [int(value) for value in line.split(":", 1)[1].split()] != [expected] * 4:
            raise RuntimeError(f"Worker retains another {field} identity")
    for field in ("CapInh", "CapPrm", "CapEff", "CapAmb"):
        line = next((line for line in status.splitlines() if line.startswith(field + ":")), "")
        if not line or int(line.split(":", 1)[1].strip(), 16) != 0:
            raise RuntimeError(f"Worker retains {field} capabilities")


def _read_codex_auth(path: Path) -> str:
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError("Codex pilot login state is not protected")
    for parent in path.parents:
        info = parent.stat()
        sticky_root = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
        if info.st_uid not in {0, os.geteuid()} or (info.st_mode & 0o022 and not sticky_root):
            raise ValueError("Codex pilot login state is not protected")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
        info = os.fstat(source.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            raise ValueError("Codex pilot login state is not protected")
        data = source.read(64 * 1024 + 1)
    if len(data) > 64 * 1024:
        raise ValueError("Codex pilot login state exceeds the handoff limit")
    try:
        text = data.decode("utf-8")
        if isinstance(json.loads(text), dict):
            return text
    except ValueError:
        raise ValueError("Codex pilot login state is unavailable or invalid") from None
    raise ValueError("Codex pilot login state is unavailable or invalid")


def _pin_review_tool(
    control: Path, attempt: Attempt, step: str, binding: dict[str, object] | None
) -> None:
    path = control / f"{attempt.dispatch_id}.review-tool.json"
    if binding is None:
        if os.path.lexists(path):
            raise ValueError("Review tool is pinned for this session")
        return
    if not os.path.lexists(path) and (
        step != "create" or not _no_launch_evidence(control, attempt)
    ):
        raise ValueError("Review tool must be pinned before session creation")
    _atomic_receipt(path, {"session": _session(attempt), "review_tool": binding})


def launch_worker(
    root: Path,
    control: Path,
    attempt: Attempt,
    identity: str,
    *,
    worker_uid: int,
    worker_gid: int,
    executable: Path,
    argv: list[str],
    cwd: Path,
    environment: dict[str, str],
    step: str,
    codex_auth_file: Path | None = None,
    docker_scope: dict[str, object] | None = None,
    group_socket: Path = _DOCKER_GROUPS_SOCKET,
    review_tool: dict[str, object] | None = None,
    detached_diagnostics: bool = False,
) -> subprocess.Popen[bytes]:
    """Start one journaled operation from trusted supervisor inputs.

    The supervisor selects and validates every input, including the pinned
    executable, workspace and private environment.  This primitive does not
    expose a client protocol or authorize caller-selected commands.
    """
    attempt.validate()
    if (
        step not in {"create", "show", "set-effort", "prompt"}
        or not executable.is_absolute()
        or not argv
        or argv[0] != str(executable)
        or (codex_auth_file is not None and (step != "create" or "CODEX_HOME" not in environment))
    ):
        raise ValueError("Invalid pinned worker executable")
    group = root / attempt.dispatch_id
    prefix = f"{attempt.dispatch_id}.{attempt.operation_key}.{step}"
    intent = control / f"{prefix}.intent.json"
    filtered = control / f"{prefix}.filter.json"
    sealed = control / f"{attempt.dispatch_id}.sealed.json"
    operation: dict[str, object] = {"attempt": asdict(attempt), "group_identity": identity}
    with supervisor_lock(control):
        active = control / "active.json"
        created = control / f"{attempt.dispatch_id}.group.json"
        if (
            active.is_symlink()
            or created.is_symlink()
            or json.loads(active.read_bytes()) != _session(attempt)
            or json.loads(created.read_bytes())
            != {"session": _session(attempt), "identity": identity}
            or (docker_scope is None and group_identity(group) != identity)
            or sealed.exists()
            or sealed.is_symlink()
        ):
            raise ValueError("Worker launch binding differs or is sealed")
        if intent.exists() or intent.is_symlink():
            raise ValueError("Worker operation outcome requires reconciliation")
        _pin_review_tool(control, attempt, step, review_tool)
        worker_request: dict[str, object] = {
            "group": str(group),
            "identity": identity,
            "uid": worker_uid,
            "gid": worker_gid,
            "argv": argv,
            "cwd": str(cwd),
            "environment": environment,
        }
        if docker_scope is not None:
            worker_request.update(
                docker_scope=docker_scope, attempt=asdict(attempt), group_socket=str(group_socket)
            )
        if codex_auth_file is not None:
            worker_request["codex_auth"] = _read_codex_auth(codex_auth_file)
        if detached_diagnostics:
            worker_request["detached_diagnostics"] = True
        _atomic_receipt(intent, operation)
        read_fd, write_fd = os.pipe()
        output = control / f"{prefix}.stdout"
        error = control / f"{prefix}.stderr"
        try:
            with output.open("xb") as stdout, error.open("xb") as stderr:
                process = subprocess.Popen(
                    [
                        sys.executable,
                        "-I",
                        str(Path(__file__).resolve()),
                        "--worker",
                        str(write_fd),
                    ],
                    stdin=subprocess.PIPE,
                    stdout=stdout,
                    stderr=stderr,
                    pass_fds=(write_fd,),
                    close_fds=True,
                )
            os.close(write_fd)
            write_fd = -1
            assert process.stdin is not None
            try:
                process.stdin.write(json.dumps(worker_request).encode("utf-8"))
            finally:
                process.stdin.close()
            witness = (
                control / f"{prefix}.launcher-exited.json"
                if docker_scope is None and step == "create"
                else None
            )
            _acknowledge_launch(process, read_fd, filtered, witness, operation)
            return process
        finally:
            os.close(read_fd)
            if write_fd != -1:
                os.close(write_fd)


def _acknowledge_launch(
    process: subprocess.Popen[bytes],
    read_fd: int,
    filtered: Path,
    witness: Path | None,
    operation: dict[str, object],
) -> None:
    if not select.select([read_fd], [], [], 30)[0]:
        raise TimeoutError("Worker launch acknowledgement is unknown")
    acknowledgement = os.read(read_fd, 4096)
    if acknowledgement == b"filter-loaded\n":
        _atomic_receipt(filtered, {**operation, "status": "filter_loaded"})
        return
    # Only the direct child handle can prove the launcher exited. A numeric PID,
    # the failure marker, or an empty cgroup could race a late join.
    if acknowledgement == b"" and witness is not None:
        try:
            status = process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            raise TimeoutError("Worker launcher exit is unknown") from None
        if status == _LAUNCHER_REFUSED:
            _atomic_receipt(witness, _launcher_refusal(operation))
    raise ValueError("Worker launch acknowledgement is unknown")


def _worker_entry(acknowledgement_fd: int) -> None:
    """Run only in the isolated trusted launcher child."""
    detached_diagnostics = False
    try:
        request = json.load(sys.stdin.buffer)
        detached_diagnostics = request.get("detached_diagnostics") is True
        os.set_inheritable(acknowledgement_fd, False)
        with open(os.devnull, "rb") as empty:
            os.dup2(empty.fileno(), 0)
        group = Path(request["group"])
        if "docker_scope" in request:
            identity = request["identity"]
            if _docker_group_request(
                request["docker_scope"],
                "join",
                Attempt(**request["attempt"]),
                identity,
                socket_path=Path(request["group_socket"]),
            ) != {"identity": identity}:
                raise ValueError("Worker did not join its Docker cgroup")
            _drop_worker_identity(request["uid"], request["gid"])
            install_worker_filter()
        else:
            if group_identity(group) != request["identity"]:
                raise ValueError("Worker group identity changed")
            enter_worker(group, uid=request["uid"], gid=request["gid"])
        home = Path(request["environment"]["HOME"])
        home.mkdir(mode=0o700, exist_ok=True)
        home_info = home.stat()
        if home.is_symlink() or home_info.st_uid != request["uid"] or home_info.st_mode & 0o077:
            raise ValueError("Worker attempt HOME is not private")
        environment = request["environment"]
        backend_home = "codex" if "CODEX_HOME" in environment else "config/opencode"
        for directory in ("state", "config", "data", "cache", backend_home):
            path = home / directory
            path.mkdir(mode=0o700, exist_ok=True)
            info = path.stat()
            if path.is_symlink() or info.st_uid != request["uid"] or info.st_mode & 0o077:
                raise ValueError("Worker attempt state is not private")
        if "codex_auth" in request:
            codex_home = home / "codex"
            if str(codex_home) != environment.get("CODEX_HOME"):
                raise ValueError("Invalid Codex attempt home")
            fd = os.open(
                codex_home / "auth.json",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
            )
            with os.fdopen(fd, "w", encoding="utf-8") as auth:
                auth.write(request["codex_auth"])
                auth.flush()
                os.fsync(auth.fileno())
        os.chdir(request["cwd"])
        os.write(acknowledgement_fd, b"filter-loaded\n")
        os.execve(request["argv"][0], request["argv"], request["environment"])
    except BaseException as exc:
        try:
            _log_detached_rejection(detached_diagnostics, "worker-entry", exc)
        finally:
            os._exit(_LAUNCHER_REFUSED)


def _cleanup_worker_home(uid: int, gid: int, base: Path, dispatch: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{32}", dispatch) or not base.is_absolute():
        raise ValueError("Invalid worker cleanup address")
    _drop_worker_identity(uid, gid)
    install_worker_filter()
    info = base.stat()
    if base.is_symlink() or info.st_uid != uid or info.st_mode & 0o077:
        raise ValueError("Worker HOME root is not private")
    target = base / dispatch
    if target.is_symlink():
        raise ValueError("Worker HOME is a symlink")
    if target.exists():
        if target.stat().st_uid != uid or not shutil.rmtree.avoids_symlink_attacks:
            raise ValueError("Worker HOME cannot be cleaned safely")
        shutil.rmtree(target)


def _read_usage_record(directory: int, name: str) -> object:
    limit = 8 * 1024 * 1024
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_size > limit
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
            ):
                return None
            return json.loads(source.read(limit + 1))
    except OSError, ValueError, RecursionError:
        return None


def _bounded_worker_records(base: Path, dispatch: str) -> Iterator[object]:
    if not base.is_absolute() or not re.fullmatch(r"[0-9a-f]{32}", dispatch):
        raise ValueError("Invalid worker usage address")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    with ExitStack() as stack:
        directory = os.open(base, flags)
        stack.callback(os.close, directory)
        for segment in (dispatch, ".acpx", "sessions"):
            directory = os.open(segment, flags, dir_fd=directory)
            stack.callback(os.close, directory)
        entries = stack.enter_context(os.scandir(directory))
        for index, entry in enumerate(entries):
            if index >= 16:
                raise ValueError("Worker session directory exceeds the usage scan bound")
            if entry.name.endswith(".json"):
                yield _read_usage_record(directory, entry.name)


def _usage_from_worker_home(
    base: Path, dispatch: str, handle: str, workspace: str, connection: str = "opencode"
) -> dict[str, object]:
    try:
        records = [
            item
            for item in _bounded_worker_records(base, dispatch)
            if isinstance(item, dict)
            and item.get("schema") == "acpx.session.v1"
            and (item.get("name"), item.get("cwd")) == (handle, workspace)
        ]
    except OSError, ValueError:
        return {"collection": "unavailable"}
    if len(records) != 1:
        return {"collection": "unavailable"}
    record = records[0]
    if connection == "codex-pilot":
        return _codex_worker_usage(base / dispatch, record, workspace)
    counters = _acpx_request_usage(record.get("request_token_usage"))
    return {
        **_acpx_record_receipt(record),
        "collection": "ok" if counters else "unavailable",
        "request_token_usage": counters,
        "counter_scope": "acp_request",
        "model_calls": None,
    }


def _acpx_request_usage(raw: object) -> dict[str, dict[str, int]]:
    if not isinstance(raw, dict) or len(raw) > 4096:
        return {}
    return {
        sha256(request.encode()).hexdigest(): counts
        for request, row in raw.items()
        if (counts := _worker_token_counts(row))
    }


def _worker_token_counts(row: object, *, codex: bool = False) -> dict[str, int]:
    if not isinstance(row, dict):
        return {}
    fields = {
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "thought_tokens",
        "total_tokens",
    }
    aliases = (
        {
            "cached_input_tokens": "cache_read_input_tokens",
            "cache_write_input_tokens": "cache_creation_input_tokens",
            "reasoning_output_tokens": "thought_tokens",
        }
        if codex
        else {}
    )
    return {
        name: value
        for field, value in row.items()
        if (name := aliases.get(field, field)) in fields
        and type(value) is int
        and 0 <= value <= 2**53 - 1
    }


def _acpx_record_receipt(record: dict[str, object]) -> dict[str, object]:
    receipt: dict[str, object] = {}
    for stored, field in (("acpx_record_id", "acpxRecordId"), ("acp_session_id", "acpSessionId")):
        value = record.get(stored)
        if isinstance(value, str) and 0 < len(value) <= 512:
            receipt[field] = sha256(value.encode()).hexdigest()
    if isinstance(messages := record.get("messages"), list):
        receipt["tool_calls"] = _acpx_tool_count(messages)
    receipt.update(_observed_acpx_profile(record.get("acpx")))
    if isinstance(cost := record.get("cumulative_cost"), dict):
        amount, currency = cost.get("amount"), cost.get("currency")
        if (
            isinstance(amount, (int, float))
            and not isinstance(amount, bool)
            and 0 <= amount < 1_000_000_000
            and isinstance(currency, str)
            and re.fullmatch("[A-Z]{3}", currency)
        ):
            receipt["cumulative_cost"] = {"amount": amount, "currency": currency}
    return receipt


def _codex_rollout_files(directory: int, depth: int, session: str) -> Generator[BinaryIO]:
    with os.scandir(directory) as entries:
        for index, entry in enumerate(entries):
            if index >= 32:
                raise ValueError("Codex rollout directory exceeds the usage scan bound")
            if depth:
                if not entry.is_dir(follow_symlinks=False) or not re.fullmatch(
                    r"\d{4}" if depth == 3 else r"\d{2}", entry.name
                ):
                    continue
                child = os.open(
                    entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=directory
                )
                try:
                    yield from _codex_rollout_files(child, depth - 1, session)
                finally:
                    os.close(child)
            elif entry.name.startswith("rollout-") and entry.name.endswith(f"-{session}.jsonl"):
                fd = os.open(
                    entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
                )
                with os.fdopen(fd, "rb") as source:
                    info = os.fstat(source.fileno())
                    if (
                        stat.S_ISREG(info.st_mode)
                        and info.st_nlink == 1
                        and info.st_uid == os.geteuid()
                        and info.st_size <= 32 * 1024 * 1024
                    ):
                        yield source


def _codex_response_usage(
    source: BinaryIO, session: str, workspace: str
) -> dict[str, dict[str, int]]:
    limit = 1024 * 1024
    raw = source.readline(limit + 1)
    header = json.loads(raw) if len(raw) <= limit else None
    if (
        not isinstance(header, dict)
        or header.get("type") != "session_meta"
        or not isinstance(meta := header.get("payload"), dict)
        or (meta.get("id"), meta.get("cwd")) != (session, workspace)
    ):
        raise ValueError("Codex rollout differs from its assigned thread and checkout")
    responses: dict[str, dict[str, int]] = {}
    for _ in range(16384):
        raw = source.readline(limit + 1)
        if not raw:
            return responses
        if len(raw) > limit:
            raise ValueError("Codex rollout line exceeds the usage scan bound")
        event = json.loads(raw)
        if not isinstance(event, dict) or event.get("type") != "token_usage_record":
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict) or payload.get("thread_id") != session:
            continue
        response_id = payload.get("response_id")
        counts = _worker_token_counts(payload.get("usage"), codex=True)
        if isinstance(response_id, str) and response_id and counts:
            key = sha256(response_id.encode()).hexdigest()
            if responses.setdefault(key, counts) != counts:
                raise ValueError("Codex recorded conflicting usage for the same response")
    raise ValueError("Codex rollout exceeds the usage scan bound")


def _codex_worker_usage(
    home: Path, acpx_record: dict[str, object], workspace: str
) -> dict[str, object]:
    receipt = _acpx_record_receipt(acpx_record)
    # The qualified Codex ACP bridge returns threadStart.thread.id as its ACP sessionId.
    session = acpx_record.get("acp_session_id")
    counts: dict[str, dict[str, int]] = {}
    collection_error = "session_identity_unavailable"
    if isinstance(session, str) and re.fullmatch(
        r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", session
    ):
        collection_error = "rollout_unavailable"
        try:
            with ExitStack() as stack:
                directory = os.open(home, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
                stack.callback(os.close, directory)
                for segment in ("codex", "sessions"):
                    directory = os.open(
                        segment, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=directory
                    )
                    stack.callback(os.close, directory)
                rollouts = stack.enter_context(closing(_codex_rollout_files(directory, 3, session)))
                source = next(rollouts, None)
                if source is not None:
                    collection_error = "response_usage_unavailable"
                    counts = _codex_response_usage(source, session, workspace)
                    if next(rollouts, None) is not None:
                        raise ValueError("More than one Codex rollout matches the same thread")
        except OSError, ValueError, RecursionError:
            counts = {}
            collection_error = "rollout_unavailable"
    return {
        **receipt,
        "collection": "ok" if counts else "unavailable",
        "request_token_usage": counts,
        "basis": "codex",
        "counter_scope": "model_response",
        "model_calls": len(counts) if counts else None,
        **({"collection_error": collection_error} if not counts else {}),
    }


def _observed_acpx_profile(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    observed: dict[str, str] = {}
    if isinstance(model := value.get("current_model_id"), str) and re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9_./:-]{0,127}", model
    ):
        observed["effective_model"] = model
    options = value.get("config_options")
    if isinstance(options, list):
        efforts = {
            effort
            for option in options
            if isinstance(option, dict)
            and option.get("id") in ("effort", "reasoning_effort")
            and isinstance(effort := option.get("currentValue"), str)
            and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", effort)
        }
        if len(efforts) == 1:
            observed["effective_effort"] = efforts.pop()
    return observed


def _acpx_tool_count(messages: list[object]) -> int:
    tools: set[str] = set()
    for message in messages:
        if not isinstance(message, dict) or not isinstance(agent := message.get("Agent"), dict):
            continue
        if not isinstance(content := agent.get("content"), list):
            continue
        for block in content:
            if (
                isinstance(block, dict)
                and isinstance(tool := block.get("ToolUse"), dict)
                and isinstance(identity := tool.get("id"), str)
            ):
                tools.add(identity)
    return len(tools)


def _retain_worker_usage(config: PilotConfig, control: Path, attempt: Attempt) -> dict[str, object]:
    path = control / f"{attempt.dispatch_id}.{attempt.operation_key}.usage.json"
    with supervisor_lock(control):
        if path.is_symlink():
            raise ValueError("Invalid worker usage receipt")
        if path.is_file():
            result = json.loads(path.read_bytes())
            if not isinstance(result, dict):
                raise ValueError("Invalid worker usage receipt")
            return result
        receipt: dict[str, object] = {"collection": "unavailable"}
        try:
            probe = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(Path(__file__).resolve()),
                    "--collect-usage",
                    str(config.worker_uid),
                    str(config.worker_gid),
                    config.home,
                    attempt.dispatch_id,
                    attempt.handle,
                    str(config.workspace_for(attempt)),
                    config.connection,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env={"PATH": "/usr/bin:/bin"},
                check=True,
                timeout=3,
            )
            result = json.loads(probe.stdout)
            if isinstance(result, dict):
                receipt = result
        except OSError, ValueError, subprocess.SubprocessError:
            pass
        _atomic_receipt(path, receipt)
        return receipt


def _publish_prompt(config: PilotConfig, attempt: Attempt, prompt: str) -> Path:
    directory = Path(config.handoff)
    info = directory.stat()
    if (
        directory.is_symlink()
        or not directory.is_dir()
        or info.st_uid != os.geteuid()
        or info.st_gid != config.worker_gid
        or info.st_mode & 0o027
        or not info.st_mode & 0o010
    ):
        raise ValueError("Pilot handoff directory is not protected")
    payload = prompt.encode("utf-8")
    if len(payload) > 1024 * 1024:
        raise ValueError("Pilot prompt is too large")
    target = directory / f"{attempt.dispatch_id}.{attempt.operation_key}.prompt"
    descriptor, temporary = tempfile.mkstemp(prefix=".prompt-", dir=directory)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fchown(stream.fileno(), -1, config.worker_gid)
            os.fchmod(stream.fileno(), 0o440)
            os.fsync(stream.fileno())
        try:
            os.link(temporary, target, follow_symlinks=False)
        except FileExistsError:
            target_info = target.lstat()
            if (
                target.is_symlink()
                or target_info.st_uid != os.geteuid()
                or target_info.st_gid != config.worker_gid
                or target_info.st_mode & 0o237
                or target.read_bytes() != payload
            ):
                raise ValueError("Pilot prompt conflicts") from None
        parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return target


def _mcp_key() -> str:
    return sha256(b"factory-pilot-mcp-v1").hexdigest()


def _pilot_command(
    config: PilotConfig, attempt: Attempt, step: str, prompt: Path | None, mcp: Path | None = None
) -> list[str]:
    workspace = config.workspace_for(attempt)
    base = [
        config.acpx,
        "--cwd",
        str(workspace),
        "--format",
        "json",
        "--approve-all",
        "--non-interactive-permissions",
        "fail",
        "--model",
        config.model,
    ]
    if mcp is not None:
        base.extend(("--mcp-config", str(mcp)))
    base.append(config.connection)
    if step == "create" and prompt is None:
        return [*base, "sessions", "new", "--name", attempt.handle]
    if step == "show" and prompt is None:
        return [*base, "sessions", "show", attempt.handle]
    if step == "set-effort" and prompt is None:
        return [*base, "set", config.effort_option, config.effort, "-s", attempt.handle]
    if step == "prompt" and prompt:
        return [*base, "prompt", "-s", attempt.handle, "--file", str(prompt)]
    raise ValueError("Unsupported pilot operation")


def _pilot_environment(config: PilotConfig, attempt: Attempt) -> dict[str, str]:
    home = Path(config.home) / attempt.dispatch_id
    backend = config.backend_files()[0][0]
    environment = {
        "HOME": str(home),
        "XDG_STATE_HOME": str(home / "state"),
        "XDG_CONFIG_HOME": str(home / "config"),
        "XDG_DATA_HOME": str(home / "data"),
        "XDG_CACHE_HOME": str(home / "cache"),
        "PATH": ":".join(
            [str(Path(config.node).parent), str(Path(backend).parent), "/usr/bin", "/bin"]
        ),
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "safe.directory",
        "GIT_CONFIG_VALUE_0": str(config.workspace_for(attempt)),
        "GIT_OPTIONAL_LOCKS": "0",
        "FACTORY_PILOT_NODE": attempt.node_id,
        "FACTORY_PILOT_DISPATCH": attempt.dispatch_id,
        "FACTORY_PILOT_REPORT_SOCKET": config.report_socket,
    }
    if config.connection == "opencode":
        key = os.environ.get("OPENROUTER_API_KEY")
        if not key:
            raise ValueError("Pilot model credential is unavailable")
        environment.update(
            OPENROUTER_API_KEY=key, OPENCODE_CONFIG_DIR=str(home / "config/opencode")
        )
    elif config.connection == "codex-pilot":
        assert config.codex is not None
        environment.update(
            CODEX_HOME=str(home / "codex"),
            CODEX_PATH=config.codex,
            INITIAL_AGENT_MODE="workspace-write",
        )
    return environment


def execute_pilot_step(
    config: PilotConfig,
    attempt: Attempt,
    step: str,
    prompt: str | None,
    *,
    started: threading.Event | None = None,
    tool_enabled: bool = False,
    review_tool: ReviewToolBinding | None = None,
) -> dict[str, object]:
    """Execute one fixed-profile command; never retry an uncertain launch."""
    config.validate()
    attempt.validate()
    if tool_enabled and (
        config.connection not in {"codex-pilot", "image-acp"} or not config.factory_tool_enabled
    ):
        raise ValueError("Worker tool requires the qualified ACP profile")
    if review_tool is not None:
        review_tool.validate(attempt.node_id, attempt.dispatch_id)
        if (
            not tool_enabled
            or (config.docker_scope is not None and config.connection != "image-acp")
            or review_tool.handle != attempt.handle
        ):
            raise ValueError("Review tool differs from its launched session")
    review_binding = asdict(review_tool) if review_tool is not None else None
    if not attempt.handle.startswith(attempt.run_id + "-") or not attempt.handle.endswith(
        f"-e{attempt.generation}"
    ):
        raise ValueError("Pilot session does not match its attempt")
    if (step == "prompt" and not isinstance(prompt, str)) or (
        step != "prompt" and prompt is not None
    ):
        raise ValueError("Invalid pilot prompt")
    prompt_hash = sha256(prompt.encode("utf-8")).hexdigest() if prompt is not None else None
    control = Path(config.control)
    prefix = f"{attempt.dispatch_id}.{attempt.operation_key}.{step}"
    result_path = control / f"{prefix}.result.json"
    if result_path.exists():
        if result_path.is_symlink():
            raise ValueError("Invalid pilot result")
        result = json.loads(result_path.read_bytes())
        if (
            not isinstance(result, dict)
            or result.get("attempt") != asdict(attempt)
            or result.get("step") != step
            or result.get("prompt_sha256") != prompt_hash
            or result.get("tool_enabled", False) != tool_enabled
            or result.get("review_tool") != review_binding
        ):
            raise ValueError("Pilot result belongs to another operation")
        if started is not None:
            started.set()
        return result
    root = Path(config.cgroup_root)
    identity = _prepare_attempt(config, attempt)
    handoff = _publish_prompt(config, attempt, prompt) if prompt is not None else None
    mcp = None
    if tool_enabled:
        mcp_data = {
            "mcpServers": [
                {
                    "name": "factory",
                    "command": sys.executable,
                    "args": [
                        "-I",
                        str(Path(__file__).resolve()),
                        "--mcp-stdio",
                        config.report_socket,
                        attempt.node_id,
                        attempt.dispatch_id,
                        *([json.dumps(review_binding, sort_keys=True)] if review_tool else []),
                    ],
                    "env": [],
                }
            ]
        }
        mcp = _publish_prompt(
            config, replace(attempt, operation_key=_mcp_key()), json.dumps(mcp_data)
        )
    argv = _pilot_command(config, attempt, step, handoff, mcp)
    process = launch_worker(
        root,
        control,
        attempt,
        identity,
        worker_uid=config.worker_uid,
        worker_gid=config.worker_gid,
        executable=Path(config.acpx),
        argv=argv,
        cwd=config.workspace_for(attempt),
        environment=_pilot_environment(config, attempt),
        step=step,
        codex_auth_file=Path(config.codex_auth_file)
        if step == "create" and config.codex_auth_file
        else None,
        docker_scope=config.docker_scope,
        group_socket=config.group_socket,
        review_tool=review_binding,
        detached_diagnostics=config.connection == "image-acp",
    )
    if started is not None:
        started.set()
    exit_code = process.wait()
    if step == "prompt":
        seal_and_stop(
            root,
            control,
            attempt,
            identity,
            step=step,
            timeout=30,
            docker_scope=config.docker_scope,
            group_socket=config.group_socket,
        )
    output = (control / f"{prefix}.stdout").read_bytes()
    error = (control / f"{prefix}.stderr").read_bytes()
    if len(output) + len(error) > 8 * 1024 * 1024:
        raise ValueError("Pilot output exceeds the protected transport limit")
    result = {
        "attempt": asdict(attempt),
        "step": step,
        "prompt_sha256": prompt_hash,
        "tool_enabled": tool_enabled,
        "group_identity": identity,
        "exit_code": exit_code,
        "stdout": output.decode("utf-8"),
        "stderr": error.decode("utf-8"),
        **({"review_tool": review_binding} if review_tool is not None else {}),
    }
    _atomic_receipt(result_path, result)
    return result


def linux_peer_uid(connection: socket.socket) -> int:
    """Read the kernel-provided Unix socket peer UID on Linux."""
    option = getattr(socket, "SO_PEERCRED", None)
    if sys.platform != "linux" or not isinstance(option, int):
        raise ValueError("Linux socket peer credentials are unavailable")
    _, uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, option, 12))
    return int(uid)


def supervisor_request(path: Path, supervisor_uid: int, request: dict[str, object]) -> object:
    """Call the explicitly configured supervisor and verify its OS identity."""
    if (
        supervisor_uid < 0
        or (
            supervisor_uid == 0
            and path
            not in {_DOCKER_GROUPS_SOCKET, _DOCKER_SUPERVISOR_SOCKET, _SANDBOX_GROUPS_SOCKET}
        )
        or path.is_symlink()
    ):
        raise ValueError("Invalid supervisor identity")
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != supervisor_uid:
        raise ValueError("Supervisor socket identity differs")
    payload = json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n"
    if len(payload) > 4 * 1024 * 1024:
        raise ValueError("Supervisor request is too large")
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(40)
        connection.connect(str(path))
        if linux_peer_uid(connection) != supervisor_uid:
            raise ValueError("Supervisor peer identity differs")
        connection.sendall(payload)
        with connection.makefile("rb") as stream:
            raw = stream.readline(16 * 1024 * 1024 + 1)
    if not raw:
        raise ConnectionError("Supervisor response was interrupted")
    if len(raw) > 16 * 1024 * 1024 or not raw.endswith(b"\n"):
        raise ValueError("Supervisor response is invalid")
    response = json.loads(raw)
    if not isinstance(response, dict) or response.get("ok") is not True:
        raise ValueError("Supervisor operation is unknown or rejected")
    return response["result"]


def _docker_group_request(
    scope: dict[str, object],
    action: str,
    attempt: Attempt | None = None,
    identity: str | None = None,
    *,
    socket_path: Path = _DOCKER_GROUPS_SOCKET,
) -> object:
    if socket_path not in {_DOCKER_GROUPS_SOCKET, _SANDBOX_GROUPS_SOCKET}:
        raise ValueError("Unqualified container worker group socket")
    request: dict[str, object] = {
        "action": action,
        "scope": scope,
        "attempt": asdict(attempt) if attempt is not None else None,
        "identity": identity,
    }
    # After Control restarts, reconcile the exact operation on the rebound socket.
    deadline = time.monotonic() + 15
    while True:
        try:
            return supervisor_request(socket_path, 0, request)
        except ConnectionError, FileNotFoundError, TimeoutError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)


def _prepare_attempt(config: PilotConfig, attempt: Attempt) -> str:
    control = Path(config.control)
    if config.docker_scope is None:
        return prepare_group(
            Path(config.cgroup_root), control, attempt, worker_uid=config.worker_uid
        )
    with supervisor_lock(control):
        session = _session(attempt)
        intent = control / "active.json"
        created = control / f"{attempt.dispatch_id}.group.json"
        if (control / f"{attempt.dispatch_id}.sealed.json").exists():
            raise ValueError("Worker group is sealed")
        _atomic_receipt(intent, session)
        result = _docker_group_request(
            config.docker_scope, "prepare", attempt, socket_path=config.group_socket
        )
        identity: object = result.get("identity") if isinstance(result, dict) else None
        if not isinstance(identity, str):
            raise ValueError("Docker worker group creation is unconfirmed")
        _atomic_receipt(created, {"session": session, "identity": identity})
        return identity


def _validate_service_boundary(config: PilotConfig) -> None:
    status = Path("/proc/self/status").read_text(encoding="utf-8")
    cgroups = Path("/proc/self/cgroup").read_text(encoding="ascii").splitlines()
    current = next((line[3:] for line in cgroups if line.startswith("0::")), None)
    if (
        sys.platform != "linux"
        or Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        != config.boot_id
        or "NoNewPrivs:\t1" not in status
        or "Seccomp:\t2" not in status
    ):
        raise ValueError("Supervisor service boundary is not established")
    if config.docker_scope is not None:
        hello = _docker_group_request(config.docker_scope, "hello", socket_path=config.group_socket)
        if hello != {"ready": True}:
            raise ValueError("Docker worker boundary is unconfirmed")
    elif (
        Path("/proc/self/ns/ipc").stat().st_ino == config.host_ipc_inode
        or current is None
        or Path("/sys/fs/cgroup" + current) != Path(config.cgroup_root)
    ):
        raise ValueError("Supervisor service boundary is not established")


def _prepare_service_socket(config: PilotConfig) -> Path:
    path = Path(config.socket)
    parent = path.parent
    parent_info = parent.stat()
    if (
        parent.is_symlink()
        or parent_info.st_uid != os.geteuid()
        or parent_info.st_gid != config.operator_gid
        or parent_info.st_mode & 0o027
        or not parent_info.st_mode & 0o010
    ):
        raise ValueError("Supervisor socket directory is not protected")
    if path.is_symlink():
        raise ValueError("Invalid supervisor socket")
    if path.exists():
        info = path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError("Foreign supervisor socket")
        with socket.socket(socket.AF_UNIX) as probe:
            code = probe.connect_ex(str(path))
        if code not in {errno.ECONNREFUSED, errno.ENOENT}:
            raise ValueError("Supervisor is already active")
        path.unlink()
    return path


def docker_configuration(
    scope: dict[str, object], *, sandbox_worker_groups: bool = False, detached: bool = False
) -> PilotConfig:
    """Read one immutable image profile before the runtime starts work."""
    profile = Path("/etc/overfactory") / (
        "detached-worker.json" if detached else "docker-worker.json"
    )
    try:
        if profile.resolve() != profile or any(
            item.stat().st_uid != 0 or item.stat().st_mode & 0o022
            for item in (profile, *profile.parents)
        ):
            raise ValueError("Docker supervisor image configuration is not protected")
        tools = json.loads(profile.read_bytes())
    except OSError:
        raise ValueError("Qualified Docker worker profile is unavailable") from None
    paths = (
        {"node", "acpx", "backend"}
        if detached
        else {"node", "acpx", "codex", "codex_acp", "codex_acp_lock"}
    )
    hashes = {"node_sha256", "acpx_sha256", "backend_sha256"} if detached else set()
    if not isinstance(tools, dict) or set(tools) != paths | hashes | {"model", "effort"}:
        raise ValueError("Docker image has no qualified ACPX profile")
    if (
        any(not isinstance(tools[key], str) or not Path(tools[key]).is_absolute() for key in paths)
        or any(
            not isinstance(tools[key], str) or not re.fullmatch(r"[0-9a-f]{64}", tools[key])
            for key in hashes
        )
        or not isinstance(tools["model"], str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./:-]{0,127}", tools["model"])
        or not isinstance(tools["effort"], str)
        or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", tools["effort"])
    ):
        raise ValueError("Invalid immutable Docker worker profile")
    supervisor_directory = _DOCKER_SUPERVISOR_SOCKET.parent
    worker_directory = Path("/run/overfactory-worker")
    home = worker_directory / "home"
    handoff = worker_directory / "handoff"
    control = supervisor_directory / "operations"
    workspace = Path("/workspace")
    worker = DOCKER_WORKER_ID
    for directory, uid, gid, mode in (
        (supervisor_directory, 0, 0, 0o710),
        (worker_directory, 0, worker, 0o710),
        (control, 0, 0, 0o700),
        (handoff, 0, worker, 0o710),
        (home, worker, worker, 0o700),
    ):
        if not directory.exists():
            directory.mkdir(mode=0o700)
            os.chown(directory, uid, gid)
            directory.chmod(mode)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or (info.st_uid, info.st_gid) != (uid, gid):
            raise ValueError("Docker supervisor directory identity changed")
        if stat.S_IMODE(info.st_mode) != mode:
            raise ValueError("Docker supervisor directory is not protected")
    config = PilotConfig(
        cgroup_root="/sys/fs/cgroup",
        control=str(control),
        socket=str(_DOCKER_SUPERVISOR_SOCKET),
        report_socket=str(worker_directory / "report.sock"),
        handoff=str(handoff),
        controller=str(workspace),
        home=str(home),
        boot_id=Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip(),
        host_ipc_inode=0,
        supervisor_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),
        python_sha256=sha256(Path(sys.executable).resolve().read_bytes()).hexdigest(),
        acpx=tools["acpx"],
        acpx_sha256=tools.get(
            "acpx_sha256", "cd1424160cc08eee0a62ecc835c88c86905672bb55558c4057d7061254932de7"
        ),
        node=tools["node"],
        node_sha256=tools.get(
            "node_sha256", "1c6d564647e74cc38562d7d7b163a7bd81261a67a2adbe2b535129f0b560a7a4"
        ),
        registry_sha256=sha256((workspace / ".acpxrc.json").read_bytes()).hexdigest(),
        model=tools["model"],
        effort=tools["effort"],
        operator_uid=0,
        operator_gid=0,
        worker_uid=worker,
        worker_gid=worker,
        factory_tool_enabled=detached,
        connection="image-acp" if detached else "codex-pilot",
        codex_acp=tools.get("codex_acp"),
        codex_acp_sha256=None if detached else _CODEX_ACP_SHA256,
        codex_acp_lock=tools.get("codex_acp_lock"),
        codex=tools.get("codex"),
        codex_sha256=None if detached else _CODEX_SHA256,
        codex_auth_file=None if detached else "/root/.codex/auth.json",
        image_backend=tools.get("backend"),
        image_backend_sha256=tools.get("backend_sha256"),
        docker_scope=scope,
        sandbox_worker_groups=sandbox_worker_groups,
    )
    config.validate()
    config.require_registry(workspace)
    if config.codex_auth_file is not None:
        try:
            _read_codex_auth(Path(config.codex_auth_file))
        except OSError:
            raise ValueError("Qualified Docker Codex credentials are unavailable") from None
    return config


def _log_detached_rejection(enabled: bool, phase: str, exc: BaseException) -> None:
    if enabled:
        frames = extract_tb(exc.__traceback__, limit=-4)
        print(
            json.dumps(
                {
                    "event": "detached_supervisor_rejected",
                    "phase": phase,
                    "error": type(exc).__name__,
                    "errno": exc.errno if isinstance(exc, OSError) else None,
                    "frames": [[frame.name, frame.lineno] for frame in frames],
                }
            ),
            file=sys.stderr,
            flush=True,
        )


def _start_operation(
    config: PilotConfig,
    control: Path,
    attempt: Attempt,
    step: str,
    prompt: str | None,
    tool_enabled: bool = False,
    *,
    review_tool: ReviewToolBinding | None = None,
) -> dict[str, object]:
    started = threading.Event()
    failure: list[bool] = []

    def execute() -> None:
        try:
            execute_pilot_step(
                config,
                attempt,
                step,
                prompt,
                started=started,
                tool_enabled=tool_enabled,
                review_tool=review_tool,
            )
        except Exception as exc:
            failure.append(True)
            failed = control / f"{attempt.dispatch_id}.{attempt.operation_key}.{step}.failed.json"
            try:
                _atomic_receipt(failed, {"attempt": asdict(attempt), "step": step})
            except OSError, ValueError:
                pass
            _log_detached_rejection(config.connection == "image-acp", step, exc)
        finally:
            started.set()

    threading.Thread(target=execute, daemon=True).start()
    if not started.wait(35) or failure:
        raise ValueError("Pilot launch outcome is unknown")
    return {"started": True}


def _stop_operation(config: PilotConfig, control: Path, attempt: Attempt) -> dict[str, object]:
    created = control / f"{attempt.dispatch_id}.group.json"
    if created.is_symlink():
        raise ValueError("Invalid worker group record")
    if not created.exists():
        if config.docker_scope is not None:
            return _prove_docker_uncreated(
                config.docker_scope, control, attempt, socket_path=config.group_socket
            )
        return _local_noncreation(config, control, attempt)
    try:
        group_record = json.loads(created.read_bytes())
    except ValueError as exc:
        raise ValueError("Invalid worker group record") from exc
    if not isinstance(group_record, dict) or not isinstance(group_record.get("identity"), str):
        raise ValueError("Invalid worker group record")
    if group_record.get("session") != _session(attempt):
        raise ValueError("Worker group belongs to another attempt")
    steps = [
        step
        for step in ("create", "prompt")
        if (control / f"{attempt.dispatch_id}.{attempt.operation_key}.{step}.filter.json").is_file()
        or _failed_before_launch(control, attempt, step)
    ]
    if (
        not steps
        and config.docker_scope is None
        and _initial_launcher_exited(control, attempt, group_record["identity"])
    ):
        steps = ["create"]
    if not steps and _no_launch_evidence(control, attempt):
        steps = ["create"]
    before_prompt = (
        not steps
        and config.connection == "image-acp"
        and _bound_before_prompt(control, attempt, group_record["identity"])
    )
    if before_prompt:
        steps = ["prompt"]
    if len(steps) != 1:
        raise ValueError("Worker operation has no unique filter acknowledgement")
    proof = seal_and_stop(
        Path(config.cgroup_root),
        control,
        attempt,
        group_record["identity"],
        step=steps[0],
        timeout=30,
        docker_scope=config.docker_scope,
        group_socket=config.group_socket,
        before_prompt=before_prompt,
    )
    return {"proof_id": proof}


def _string_graph_key(*values: str) -> str:
    """Match the Runtime graph identity for a list of string fields."""
    checksum = sha256(b"[")
    for value in values:
        field = ("str:" + value).encode()
        checksum.update(b"S" + len(field).to_bytes(8, "big") + field)
    checksum.update(b"]")
    return checksum.hexdigest()


def _create_operation_key(attempt: Attempt) -> str:
    return _string_graph_key(attempt.run_id, attempt.dispatch_id, "create")


def _local_noncreation(
    config: PilotConfig, control: Path, attempt: Attempt, *, release: bool = False
) -> dict[str, object]:
    attempt.validate()
    if (
        config.docker_scope is not None
        or control != Path(config.control)
        or attempt.operation_key != _create_operation_key(attempt)
        or not attempt.handle.startswith(attempt.run_id + "-")
        or not attempt.handle.endswith(f"-e{attempt.generation}")
    ):
        raise ValueError("Worker noncreation belongs to another attempt or supervisor")
    config.validate()
    _validate_service_boundary(config)
    root = Path(config.cgroup_root)
    _validate_worker_root(root, config.worker_uid)
    workspace = config._checkout_for(attempt)
    stopped = control / f"{attempt.dispatch_id}.stopped.json"
    released = control / f"{attempt.dispatch_id}.released.json"
    active = control / "active.json"
    with supervisor_lock(control):
        if os.path.lexists(root / attempt.dispatch_id) or any(
            item not in {stopped, released} for item in control.glob(f"{attempt.dispatch_id}.*")
        ):
            raise ValueError("Worker cgroup or operation evidence is unresolved")
        has_proof = stopped.is_file() and not stopped.is_symlink()
        if os.path.lexists(active):
            if not has_proof or active.is_symlink():
                raise ValueError("Worker reservation prevents a noncreation proof")
            reservation = json.loads(active.read_bytes())
            if (
                not isinstance(reservation, dict)
                or reservation.get("dispatch_id") == attempt.dispatch_id
            ):
                raise ValueError("Worker reservation conflicts with its noncreation proof")
        if not has_proof and (release or os.path.lexists(released)):
            raise ValueError("Worker noncreation receipt is unavailable")
        evidence: dict[str, object] = {
            "attempt": asdict(attempt),
            "delegated_root": group_identity(root),
            "workspace": str(workspace),
            "status": "not_created",
        }
        proof_id = sha256(
            json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        record = {**evidence, "proof_id": proof_id}
        if os.path.lexists(released) and (
            released.is_symlink() or json.loads(released.read_bytes()) != record
        ):
            raise ValueError("Worker release conflicts with its noncreation proof")
        # The same atomic receipt both proves noncreation and seals prepare_group.
        _atomic_receipt(stopped, record)
        if release:
            _release_uncreated(control, attempt, record)
        return {"proof_id": proof_id, "kind": "not_created"}


def _prove_docker_uncreated(
    scope: dict[str, object],
    control: Path,
    attempt: Attempt,
    *,
    socket_path: Path = _DOCKER_GROUPS_SOCKET,
) -> dict[str, object]:
    with supervisor_lock(control):
        stopped = control / f"{attempt.dispatch_id}.stopped.json"
        if stopped.is_file():
            return _cessation_receipt(control, attempt)
        active = control / "active.json"
        if (
            active.is_symlink()
            or (active.exists() and json.loads(active.read_bytes()) != _session(attempt))
            or (control / f"{attempt.dispatch_id}.group.json").exists()
            or not _no_launch_evidence(control, attempt)
        ):
            raise ValueError("Docker worker group creation is unconfirmed")
        result = _docker_group_request(scope, "verify-uncreated", attempt, socket_path=socket_path)
        proof = result.get("proof_id") if isinstance(result, dict) else None
        if (
            not isinstance(proof, str)
            or not re.fullmatch(r"[0-9a-f]{64}", proof)
            or result != {"proof_id": proof, "kind": "not_created"}
        ):
            raise ValueError("Docker worker noncreation is unconfirmed")
        _atomic_receipt(
            stopped, {"attempt": asdict(attempt), "status": "not_created", "proof_id": proof}
        )
        return {"proof_id": proof, "kind": "not_created"}


def _release_uncreated(control: Path, attempt: Attempt, record: dict[str, object]) -> None:
    active = control / "active.json"
    released = control / f"{attempt.dispatch_id}.released.json"
    if active.is_symlink() or released.is_symlink():
        raise ValueError("Unsafe worker release")
    if active.is_file() and json.loads(active.read_bytes()) == _session(attempt):
        _atomic_receipt(released, record)
        active.unlink()
    elif not active.exists():
        _atomic_receipt(released, record)
    elif not released.is_file() or json.loads(released.read_bytes()) != record:
        raise ValueError("Worker release differs from the original attempt")


def _cessation_receipt(control: Path, attempt: Attempt) -> dict[str, object]:
    path = control / f"{attempt.dispatch_id}.stopped.json"
    if path.is_symlink():
        raise ValueError("Invalid cessation receipt")
    receipt = json.loads(path.read_bytes())
    if receipt.get("attempt") != asdict(attempt):
        raise ValueError("Cessation receipt belongs to another attempt")
    if receipt.get("status") == "not_created" and isinstance(receipt.get("proof_id"), str):
        return {"proof_id": receipt["proof_id"], "kind": "not_created"}
    if receipt.get("status") != "effects_stopped":
        raise ValueError("Invalid cessation receipt status")
    return {"proof_id": sha256(path.read_bytes()).hexdigest()}


def _operation_result(control: Path, attempt: Attempt, step: str) -> dict[str, object]:
    path = control / f"{attempt.dispatch_id}.{attempt.operation_key}.{step}.result.json"
    if path.is_symlink():
        raise ValueError("Invalid pilot result")
    if not path.exists():
        failed = control / f"{attempt.dispatch_id}.{attempt.operation_key}.{step}.failed.json"
        if failed.exists() or failed.is_symlink():
            raise ValueError("Pilot operation outcome is unknown")
        intent = control / f"{attempt.dispatch_id}.{attempt.operation_key}.{step}.intent.json"
        if intent.is_symlink() or not intent.is_file():
            raise ValueError("Pilot operation has no durable intent")
        return {"state": "pending"}
    else:
        saved = json.loads(path.read_bytes())
        if saved.get("attempt") != asdict(attempt) or saved.get("step") != step:
            raise ValueError("Pilot result belongs to another operation")
        return {"state": "returned", "value": saved}


def _pilot_start_request(
    config: PilotConfig, control: Path, attempt: Attempt, request: dict[str, object]
) -> dict[str, object]:
    step, prompt = request["step"], request["prompt"]
    if not isinstance(step, str) or (prompt is not None and not isinstance(prompt, str)):
        raise ValueError("Invalid pilot operation")
    required = {"action", "attempt", "step", "prompt"}
    if set(request) == required:
        return _start_operation(config, control, attempt, step, prompt)
    if (
        set(request)
        not in (required | {"tool_enabled"}, required | {"tool_enabled", "review_tool"})
        or request["tool_enabled"] is not True
        or config.connection not in {"codex-pilot", "image-acp"}
        or not config.factory_tool_enabled
    ):
        raise ValueError("Invalid pilot tool request")
    if "review_tool" not in request:
        return _start_operation(config, control, attempt, step, prompt, True)
    binding = request["review_tool"]
    if not isinstance(binding, dict) or (
        config.docker_scope is not None and config.connection != "image-acp"
    ):
        raise ValueError("Invalid Review tool request")
    review_tool = ReviewToolBinding(**binding)
    review_tool.validate(attempt.node_id, attempt.dispatch_id)
    if review_tool.handle != attempt.handle:
        raise ValueError("Review tool differs from its launched session")
    return _start_operation(config, control, attempt, step, prompt, True, review_tool=review_tool)


def _pilot_request(config: PilotConfig, control: Path, payload: bytes) -> dict[str, object]:
    if len(payload) > 4 * 1024 * 1024 or not payload.endswith(b"\n"):
        raise ValueError("Invalid pilot request")
    request = json.loads(payload)
    if not isinstance(request, dict):
        raise ValueError("Invalid pilot request")
    action = request["action"]
    fields = set(request)
    if action == "hello" and fields == {"action"}:
        scope_field = "worker_scope" if config.sandbox_worker_groups else "docker_scope"
        return {
            "worker_uid": config.worker_uid,
            "worker_gid": config.worker_gid,
            "report_socket": config.report_socket,
            "connection": config.connection,
            "model": config.model,
            "effort": config.effort,
            "factory_tool_enabled": config.factory_tool_enabled,
            "registry_sha256": config.registry_sha256,
            "acpx_sha256": config.acpx_sha256,
            "backend_argv": config.backend_argv(),
            **({scope_field: config.docker_scope} if config.docker_scope is not None else {}),
            **({"shared_checkout": config.controller} if config.shared_checkout else {}),
        }
    attempt = Attempt(**request["attempt"])
    attempt.validate()
    if action in ("start", "result"):
        step = request["step"]
        if step not in {"create", "show", "set-effort", "prompt"}:
            raise ValueError("Invalid pilot operation")
        if action == "start":
            return _pilot_start_request(config, control, attempt, request)
        if action == "result" and fields == {"action", "attempt", "step"}:
            return _operation_result(control, attempt, step)
    if fields != {"action", "attempt"}:
        raise ValueError("Invalid pilot action")
    if action in ("stop", "receipt"):
        result = (
            _stop_operation(config, control, attempt)
            if action == "stop"
            else _cessation_receipt(control, attempt)
        )
        if result.get("proof_id") and result.get("kind", "effects_stopped") == "effects_stopped":
            result["usage"] = _retain_worker_usage(config, control, attempt)
        return result
    if action == "prepare":
        config.validate()
        config.workspace_for(attempt)
        identity = _prepare_attempt(config, attempt)
        return {"group_identity": identity}
    if action == "release":
        if config.docker_scope is None and not os.path.lexists(
            control / f"{attempt.dispatch_id}.group.json"
        ):
            _local_noncreation(config, control, attempt, release=True)
            return {"released": True}
        release_group(
            Path(config.cgroup_root),
            control,
            attempt,
            worker_uid=config.worker_uid,
            worker_gid=config.worker_gid,
            home=Path(config.home),
            handoff=Path(config.handoff),
            docker_scope=config.docker_scope,
            group_socket=config.group_socket,
        )
        return {"released": True}
    raise ValueError("Invalid pilot action")


def serve(config: PilotConfig) -> None:
    """Serve only the fixed Linux pilot operations to the configured Runtime UID."""
    config.validate()
    _validate_service_boundary(config)
    control = Path(config.control)
    with supervisor_lock(control):
        pass
    path = _prepare_service_socket(config)

    class Server(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True

    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            self.request.settimeout(30)
            if linux_peer_uid(self.request) != config.operator_uid:
                return
            try:
                payload = self.rfile.readline(4 * 1024 * 1024 + 1)
                result = _pilot_request(config, control, payload)
                response = {"ok": True, "result": result}
            except Exception as exc:
                _log_detached_rejection(config.connection == "image-acp", "request", exc)
                response = {"ok": False, "error": "Pilot operation is unknown or rejected"}
            self.wfile.write(json.dumps(response, ensure_ascii=False).encode("utf-8") + b"\n")

    server = Server(str(path), Handler)
    try:
        os.chown(path, -1, config.operator_gid)
        os.chmod(path, 0o660)
        server.serve_forever()
    finally:
        server.server_close()
        path.unlink(missing_ok=True)


_MCP_LIMIT = 1024 * 1024
_MCP_INSTRUCTIONS = (
    "For this assigned pilot use factory_dispatch to receive the packet and submit the final report. "
    "Use the returned immutable report ID. Correct rejected requests on this assignment. "
    "Use the protected question operations to ask and acknowledge a bound owner response."
)
_REVIEW_MCP_INSTRUCTIONS = (
    "Use the assigned Review packet and submit its typed reply. "
    "Correct rejected replies on this same assignment."
)


def _pilot_mcp_request(
    channel: str,
    node: str,
    dispatch: str | None,
    arguments: object,
    *,
    review: ReviewToolBinding | None = None,
) -> object:
    if not isinstance(arguments, dict):
        raise ValueError("Invalid tool request")
    action = arguments.get("action")
    if dispatch is None:
        if action not in {"read_packet", "ack_packet", "submit_report"}:
            raise ValueError("Named ACP permits only packet delivery and report submission")
        claimed = arguments.get("dispatch_id")
        if not isinstance(claimed, str) or not re.fullmatch(r"[0-9a-f]{32}", claimed):
            raise ValueError("Provide the dispatch_id from the current assignment")
        dispatch = claimed
        arguments = {key: value for key, value in arguments.items() if key != "dispatch_id"}
    request: dict[str, object]
    if review is not None:
        review.validate(node, dispatch)
        if (
            action not in review.actions
            or set(arguments) != {"action", "value"}
            or not isinstance(arguments["value"], dict)
        ):
            raise ValueError("Invalid Review tool request")
        request = {
            "action": "review-read-test" if action == "read_test" else "review-submit",
            "review_id": review.review_id,
            "node": review.node,
            "dispatch": review.dispatch,
            "handle": review.handle,
            "submission": review.submission,
            "value": arguments["value"],
        }
    elif action == "submit_report" and set(arguments) == {"action", "draft", "receipt_ids"}:
        if not isinstance(arguments["draft"], dict) or not isinstance(
            arguments["receipt_ids"], list
        ):
            raise ValueError("Invalid tool request")
        if (
            arguments["draft"].get("node_id") != node
            or arguments["draft"].get("dispatch_id") != dispatch
        ):
            raise ValueError("Report identity differs from the assigned dispatch")
        if not all(isinstance(item, str) and item for item in arguments["receipt_ids"]):
            raise ValueError("Invalid tool request")
        request = {"draft": arguments["draft"], "receipt_ids": arguments["receipt_ids"]}
    elif isinstance(action, str) and action in {"read_packet", "ack_packet", "ask", "ack_answer"}:
        fields = {key: value for key, value in arguments.items() if key != "action"}
        if fields.keys() & {"node_id", "dispatch_id", "final_failure"}:
            raise ValueError("Invalid tool request")
        if action == "read_packet":
            fields.setdefault("received", None)
        if action == "ask":
            if not isinstance(fields.get("request_id"), str) or not fields["request_id"].strip():
                raise ValueError("Use a stable request_id for the question")
            fields["final_failure"] = False
        request = {
            **fields,
            "action": action.replace("_", "-"),
            "node_id": node,
            "dispatch_id": dispatch,
        }
    else:
        raise ValueError("Invalid tool request")
    value = _pilot_mcp_exchange(channel, request, timeout=30)
    if action == "ask":
        poll = {
            "action": "poll-answer",
            "node_id": node,
            "dispatch_id": dispatch,
            "question_id": value,
        }
        while (value := _pilot_mcp_exchange(channel, poll, timeout=30)) is None:
            time.sleep(0.25)
    return value


def _pilot_mcp_exchange(channel: str, request: dict[str, object], *, timeout: int | None) -> object:
    payload = json.dumps(request).encode() + b"\n"
    if len(payload) > _MCP_LIMIT:
        raise ValueError("Invalid tool request")
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(timeout)
        connection.connect(channel)
        connection.sendall(payload)
        with connection.makefile("rb") as stream:
            line = stream.readline(_MCP_LIMIT + 1)
    if len(line) > _MCP_LIMIT or not line.endswith(b"\n"):
        raise ValueError("Invalid tool response")
    response = json.loads(line)
    if not isinstance(response, dict) or response.get("ok") is not True:
        code = response.get("code") if isinstance(response, dict) else None
        errors = {
            "decision_reply": (
                "Invalid Decision submission. Follow submission_schema and resubmit on this assignment."
            ),
            "acpx_continuity_unavailable": (
                "The preceding assignment receipt is missing or stale. Stop and ask the "
                "coordinator to reconcile and replace the session."
            ),
            "invalid_assessment": "Invalid report assessment; correct the assigned fields.",
            "invalid_attempt": (
                "Only FAIL_CODE or FAIL_TEST can use unsuccessful_attempt. "
                "For blockers give evidence as a string."
            ),
            "review_criteria": "Answer each selected Review criterion in review_checks.",
            "review_unavailable": "Pinned Review evidence is unavailable or stale.",
            "evidence_unavailable": "Protected evidence is unavailable.",
            "review_evidence": "Invalid Review evidence. Check the cited source against the packet.",
            "review_test_context": (
                "Invalid Review test context. Submit top-level test_context with an entry for each "
                "operation in test_context_submission, including relation and a nonempty reason."
            ),
            "review_test_reading": "Use read_test for missing protected Review test reading receipts.",
            "review_reply": "Invalid Review reply. Check direction identities, gates and evidence.",
            "qa_effect_evidence": (
                "Check effects against the accepted requirement_id and primary evidence. "
                "Match each quote to the exact line on the pinned side. Resubmit on this ticket."
            ),
            "qa_resolution_evidence": "Invalid QA resolution evidence. Check the cited changed line.",
            "qa_reply": "Invalid QA reply. Check the assigned QA evidence fields.",
        }
        message = errors.get(code) if isinstance(code, str) else None
        raise ValueError(message or "Worker request rejected; correct the assigned fields.")
    return response["result"]


def _pilot_mcp_stdio(
    channel: str,
    node: str,
    dispatch: str | None,
    review: ReviewToolBinding | None = None,
) -> None:
    if (
        not Path(channel).is_absolute()
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", node)
        or (dispatch is not None and not re.fullmatch(r"[0-9a-f]{32}", dispatch))
    ):
        raise ValueError("Invalid tool binding")
    actions = ["submit_report", "read_packet", "ack_packet"]
    if dispatch is not None:
        actions.extend(("ask", "ack_answer"))
    schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": actions,
            },
            "draft": {"type": "object"},
            "receipt_ids": {"type": "array", "items": {"type": "string"}},
            "request_id": {"type": "string"},
            "chunk": {"type": "integer", "minimum": 1},
            "received": {"type": "string"},
            "materials": {"type": "string"},
            "text": {"type": "string"},
            "question_id": {"type": "string"},
            "command_id": {"type": "string"},
            "proof_file": {"type": "string"},
        },
        "required": ["action"],
        "additionalProperties": False,
    }
    instructions = (
        _MCP_INSTRUCTIONS
        if dispatch is not None
        else "Receive this assignment's packet and submit its typed report using factory_dispatch."
    )
    if dispatch is None:
        properties = schema["properties"]
        assert isinstance(properties, dict)
        properties["dispatch_id"] = {"type": "string"}
        properties["retained_ack"] = {"type": "string"}
        schema["required"] = ["action", "dispatch_id"]
    if review is not None:
        if dispatch is None:
            raise ValueError("Review requires a fixed worker dispatch")
        review.validate(node, dispatch)
        schema = {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": review.actions},
                "value": {"type": "object"},
            },
            "required": ["action", "value"],
            "additionalProperties": False,
        }
        instructions = _REVIEW_MCP_INSTRUCTIONS
    while line := sys.stdin.buffer.readline(_MCP_LIMIT + 1):
        if len(line) > _MCP_LIMIT or not line.endswith(b"\n"):
            return
        request = None
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
                return
            if "id" not in request:
                continue
            method = request.get("method")
            result: dict[str, object]
            if method == "initialize":
                params = request.get("params", {})
                version = params.get("protocolVersion") if isinstance(params, dict) else None
                if version not in {"2024-11-05", "2025-03-26", "2025-06-18"}:
                    version = "2025-03-26"
                result = {
                    "protocolVersion": version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "factory-pilot", "version": "1"},
                    "instructions": instructions,
                }
            elif method == "tools/list":
                result = {
                    "tools": [
                        {
                            "name": "factory_dispatch",
                            "description": instructions,
                            "inputSchema": schema,
                        }
                    ]
                }
            elif method == "tools/call":
                params = request.get("params")
                if not isinstance(params, dict) or params.get("name") != "factory_dispatch":
                    raise ValueError("Invalid tool request")
                try:
                    value = _pilot_mcp_request(
                        channel,
                        node,
                        dispatch,
                        params.get("arguments"),
                        review=review,
                    )
                    arguments = params.get("arguments")
                    packet_read = (
                        isinstance(arguments, dict) and arguments.get("action") == "read_packet"
                    )
                    result = {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(value, ensure_ascii=not packet_read),
                            }
                        ]
                    }
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    message = str(exc) if type(exc) is ValueError else "Worker request rejected."
                    result = {"content": [{"type": "text", "text": message}], "isError": True}
            else:
                raise ValueError("Unsupported tool request")
            response = {"jsonrpc": "2.0", "id": request["id"], "result": result}
        except ValueError, KeyError, TypeError:
            response = {
                "jsonrpc": "2.0",
                "id": request.get("id") if isinstance(request, dict) else None,
                "error": {"code": -32600, "message": "Invalid request"},
            }
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    if len(sys.argv) in {5, 6} and sys.argv[1] == "--mcp-stdio":
        named = len(sys.argv) == 5 and sys.argv[4] == "--named-packet"
        review = ReviewToolBinding(**json.loads(sys.argv[5])) if len(sys.argv) == 6 else None
        _pilot_mcp_stdio(sys.argv[2], sys.argv[3], None if named else sys.argv[4], review)
        raise SystemExit(0)
    if len(sys.argv) == 6 and sys.argv[1] == "--cleanup":
        _cleanup_worker_home(int(sys.argv[2]), int(sys.argv[3]), Path(sys.argv[4]), sys.argv[5])
        raise SystemExit(0)
    if len(sys.argv) == 9 and sys.argv[1] == "--collect-usage":
        _drop_worker_identity(int(sys.argv[2]), int(sys.argv[3]))
        install_worker_filter()
        print(json.dumps(_usage_from_worker_home(Path(sys.argv[4]), *sys.argv[5:])))
        raise SystemExit(0)
    if len(sys.argv) >= 3 and sys.argv[1] == "--project-check":
        if not Path(sys.argv[2]).is_absolute():
            raise SystemExit("Detached command must select an absolute executable")
        _drop_worker_identity(DOCKER_WORKER_ID, DOCKER_WORKER_ID)
        install_worker_filter()
        os.execv(sys.argv[2], sys.argv[2:])
    if len(sys.argv) != 3:
        raise SystemExit("The supervisor entry is private")
    if sys.argv[1] == "--worker":
        _worker_entry(int(sys.argv[2]))
    elif sys.argv[1] == "--serve":
        config_path = Path(sys.argv[2])
        config_info = config_path.stat()
        if (
            not config_path.is_absolute()
            or config_path.resolve() != config_path
            or config_info.st_uid not in {0, os.geteuid()}
            or config_info.st_mode & 0o022
            or any(
                parent.stat().st_uid not in {0, os.geteuid()} or parent.stat().st_mode & 0o022
                for parent in config_path.parents
            )
        ):
            raise SystemExit("Supervisor configuration is not protected")
        serve(PilotConfig(**json.loads(config_path.read_bytes())))
    elif sys.argv[1] in {
        "--docker-supervisor",
        "--opensandbox-supervisor",
        "--detached-supervisor",
        "--detached-opensandbox-supervisor",
    }:
        serve(
            docker_configuration(
                json.loads(sys.argv[2]),
                sandbox_worker_groups=sys.argv[1]
                in {"--opensandbox-supervisor", "--detached-opensandbox-supervisor"},
                detached=sys.argv[1]
                in {"--detached-supervisor", "--detached-opensandbox-supervisor"},
            )
        )
    else:
        raise SystemExit("The supervisor entry is private")
