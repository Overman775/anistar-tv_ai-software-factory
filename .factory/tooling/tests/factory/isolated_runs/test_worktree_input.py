from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from unittest.mock import Mock

import pytest

from factory.contracts.runs import FactSource, RunAddress
from factory.git_environment import checkout_environment
from factory.isolated_runs import worktree, worktree_input
from factory.isolated_runs.observation_stream import (
    End,
    EndFrame,
    ObservationError,
    ObservationRequest,
    Ready,
    ReadyFrame,
    View,
    ViewFrame,
    encode_observation_frame,
)
from factory.isolated_runs.observation_transport import (
    ObservationSession,
    observation_session,
    pipe_receiver,
)
from factory.isolated_runs.observer import SUPERVISED_CANCEL, supervised_observer
from factory.isolated_runs.receiver_records import ObservationView
from factory.runtime.workflow_core import Invalid

pytestmark = pytest.mark.level("integration")


def git(root: Path, *args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.hooksPath=/dev/null", *args],
        cwd=root,
        env=checkout_environment(),
        capture_output=True,
        check=True,
        input=data,
    ).stdout


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path.resolve() / "owner checkout"
    root.mkdir()
    git(root, "init", "--initial-branch=main")
    git(root, "config", "user.name", "Worktree test")
    git(root, "config", "user.email", "worktree@example.invalid")
    git(root, "config", "core.autocrlf", "false")
    (root / "both.txt").write_bytes(b"original\n")
    (root / "deleted").write_bytes(b"original\n")
    (root / "rename old").write_bytes(b"rename fixture\n")
    (root / "binary").write_bytes(b"\0before\0")
    (root / "executable").write_bytes(b"#!/bin/sh\n")
    (root / ".gitignore").write_bytes(b".env\n")
    git(root, "add", "--all")
    git(root, "commit", "-m", "original")
    return root


def _owner(root: Path) -> tuple[bytes, ...]:
    return (
        (root / ".git/index").read_bytes(),
        git(root, "rev-parse", "HEAD"),
        git(root, "symbolic-ref", "HEAD"),
        git(root, "diff", "--cached", "--binary"),
        git(root, "diff", "--binary"),
    )


def _object_absent(root: Path, data: bytes) -> None:
    oid = git(root, "hash-object", "--no-filters", "--stdin", data=data)
    with pytest.raises(subprocess.CalledProcessError):
        git(root, "cat-file", "-e", oid.strip().decode("ascii"))


def test_captures_working_bytes_without_changing_owner(project: Path, tmp_path: Path) -> None:
    original = project / "both.txt"
    original.write_bytes(b"staged A\n")
    odd = ":(literal) staged\n\tfile"
    (project / odd).write_bytes(b"new staged file\n")
    git(project, "--literal-pathspecs", "add", "--", "both.txt", odd)
    git(project, "mv", "--", "rename old", "renamed")
    original.write_bytes(b"working B\n")
    (project / "deleted").unlink()
    (project / "binary").write_bytes(b"\0after\0")
    (project / "executable").chmod(0o755)
    extra = b"supplemental data outside the object store\n"
    ignored = b"ignored synthetic fixture outside the object store\n"
    (project / "allowed extra").write_bytes(extra)
    (project / ".env").write_bytes(ignored)
    (project / "other extra").write_bytes(b"other new file\n")
    before = _owner(project)
    before_files = {item.name: item.read_bytes() for item in project.iterdir() if item.is_file()}
    _object_absent(project, extra)
    _object_absent(project, ignored)

    approved = worktree_input.preview(project, ("allowed extra",))
    assert not approved.blocked
    assert len(approved.sha256) == 64
    assert approved.sha256 == worktree_input.preview(project, ("allowed extra",)).sha256
    assert approved.excluded == (".env", "other extra")
    assert approved.deleted == ("deleted", "rename old")
    assert git(project, "for-each-ref", "refs/factory") == b""
    result = worktree_input.capture(project, approved, key="run-a")

    assert _owner(project) == before
    assert {
        item.name: item.read_bytes() for item in project.iterdir() if item.is_file()
    } == before_files
    assert git(project, "for-each-ref", "--format=%(refname)", "refs/heads") == b"refs/heads/main\n"
    assert git(project, "rev-parse", result.ref) == result.commit.encode() + b"\n"
    materialized = tmp_path.resolve() / "separate working copy"
    git(project, "worktree", "add", "--detach", "--", str(materialized), result.ref)
    assert (materialized / "both.txt").read_bytes() == b"working B\n"
    assert (materialized / odd).read_bytes() == b"new staged file\n"
    assert (materialized / "binary").read_bytes() == b"\0after\0"
    assert (materialized / "renamed").read_bytes() == b"rename fixture\n"
    assert (materialized / "executable").stat().st_mode & 0o100
    assert not any(
        (materialized / name).exists() for name in (*approved.deleted, ".env", "allowed extra")
    )
    _object_absent(project, extra)
    _object_absent(project, ignored)

    assert worktree_input.capture(project, approved, key="run-a") == result
    (project / "allowed extra").write_bytes(b"changed required supplemental content\n")
    with pytest.raises(Invalid, match="changed after"):
        worktree_input.capture(project, approved, key="run-b")
    (project / "allowed extra").write_bytes(extra)
    (project / ".gitignore").write_bytes(b"")
    (project / "both.txt").write_bytes(b"owner's later edit\n")
    assert worktree_input.preview(project, ("allowed extra",)).sha256 != approved.sha256
    worktree_input.verify_pin(project, result)
    assert result.preview.excluded == (".env", "other extra")
    with pytest.raises(Invalid, match="changed after"):
        worktree_input.capture(project, approved, key="run-b")
    _object_absent(project, extra)
    _object_absent(project, ignored)
    git(project, "update-ref", result.ref, result.preview.head)
    with pytest.raises(Invalid, match="pin is missing or changed"):
        worktree_input.verify_pin(project, result)


@pytest.mark.parametrize("status", ["staged", "clean", "changed", "staged-removal", "supplemental"])
def test_protected_paths_block_before_capture(project: Path, status: str) -> None:
    credential = project / "synthetic.key"
    credential.write_bytes(b"fixture already staged or committed\n")
    if status != "supplemental":
        git(project, "add", "--", credential.name)
    if status in {"clean", "changed", "staged-removal"}:
        git(project, "commit", "-m", "protected-path fixture")
    if status == "staged-removal":
        git(project, "rm", "--", credential.name)
    marker = b"new synthetic credential bytes that must never be written to Git\n"
    if status in {"staged", "changed", "supplemental"}:
        credential.write_bytes(marker)
    requested = (credential.name,) if status == "supplemental" else ()
    before = _owner(project)
    _object_absent(project, marker)
    approved = worktree_input.preview(project, requested)
    assert approved.blocked == ((credential.name, "Protected path in Worktree input"),)
    with pytest.raises(Invalid, match="Resolve blocked"):
        worktree_input.capture(project, approved, key="protected")
    assert _owner(project) == before
    assert git(project, "for-each-ref", "refs/factory") == b""
    _object_absent(project, marker)


@pytest.mark.parametrize(
    "variant", ["symlink", "hardlink", "fifo", "intent", "filter", "gitlink", "skip", "conflict"]
)
def test_refuses_unverifiable_input(project: Path, variant: str) -> None:
    path = project / "both.txt"
    if variant == "symlink":
        path.unlink()
        path.symlink_to("binary")
    elif variant == "hardlink":
        path.unlink()
        path.hardlink_to(project / "binary")
    elif variant == "fifo":
        path.unlink()
        os.mkfifo(path)
    elif variant == "intent":
        path = project / "new"
        path.touch()
        git(project, "add", "--intent-to-add", "--", path.name)
    elif variant == "filter":
        (project / ".gitattributes").write_bytes(b"both.txt filter=required\n")
        git(project, "config", "filter.required.clean", "false")
        git(project, "config", "filter.required.required", "true")
    elif variant == "gitlink":
        head = git(project, "rev-parse", "HEAD").strip().decode()
        git(project, "update-index", "--cacheinfo", f"160000,{head},{path.name}")
    elif variant == "skip":
        git(project, "update-index", "--skip-worktree", "--", path.name)
    else:
        blob = git(project, "hash-object", "--stdin", "-w", data=b"conflict\n").strip()
        git(
            project,
            "update-index",
            "--index-info",
            data=b"0 "
            + b"0" * len(blob)
            + b"\tboth.txt\n"
            + b"100644 "
            + blob
            + b" 1\tboth.txt\n"
            + b"100644 "
            + blob
            + b" 2\tboth.txt\n",
        )
    index = (project / ".git/index").read_bytes()
    candidate = worktree_input.preview(project)
    assert path.name in dict(candidate.blocked)
    with pytest.raises(Invalid, match="Resolve blocked"):
        worktree_input.capture(project, candidate, key="unsafe")
    assert (project / ".git/index").read_bytes() == index
    assert git(project, "for-each-ref", "refs/factory") == b""


def test_refuses_case_only_rename_and_aliased_pin(project: Path) -> None:
    git(project, "mv", "both.txt", "BOTH.txt")
    assert dict(worktree_input.preview(project).blocked)["both.txt"] == (
        "Case or Unicode alias in Git input"
    )
    git(project, "mv", "BOTH.txt", "both.txt")
    approved = worktree_input.preview(project)
    result = worktree_input.capture(project, approved, key="original")
    (project / ".git" / result.ref).rename(project / ".git" / (result.ref + "-moved"))
    (project / ".git" / result.ref).symlink_to("original-moved")
    with pytest.raises(Invalid, match="Unsafe checkout metadata"):
        worktree_input.verify_pin(project, result)


def test_detects_capture_race(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = project / "both.txt"
    path.write_bytes(b"approved work\n")
    owner = _owner(project)
    approved = worktree_input.preview(project)
    original = worktree_input._git

    def race(
        checkout: worktree_input.CheckoutIdentity,
        *args: str,
        data: bytes | None = None,
        env: dict[str, str] | None = None,
        optional: bool = False,
    ) -> bytes:
        outcome = original(checkout, *args, data=data, env=env, optional=optional)
        if args[0] == "commit-tree":
            path.write_bytes(b"new owner edit\n")
        return outcome

    with monkeypatch.context() as patch:
        patch.setattr(worktree_input, "_git", race)
        with pytest.raises(Invalid, match="changed during"):
            worktree_input.capture(project, approved, key="race")
    assert git(project, "for-each-ref", "refs/factory") == b""
    assert path.read_bytes() == b"new owner edit\n"
    assert (project / ".git/index").read_bytes() == owner[0]


def test_recovers_after_crash_before_pin(project: Path) -> None:
    (project / "both.txt").write_bytes(b"approved work\n")
    owner = _owner(project)
    approved = worktree_input.preview(project)
    module = worktree_input.__file__
    assert module is not None
    source = """
import asyncio
import os
import sys
from pathlib import Path
from unittest.mock import Mock
from factory.isolated_runs import worktree, worktree_input

root = Path(sys.argv[1])
original = worktree_input._git

def crash_before_pin(checkout, *args, **options):
    if args[0] == "update-ref":
        os._exit(43)
    return original(checkout, *args, **options)

worktree_input._git = crash_before_pin
worktree_input.capture(root, worktree_input.preview(root), key="lost")
"""
    child = subprocess.run(
        [sys.executable, "-B", "-c", source, str(project)],
        env={**checkout_environment(), "PYTHONPATH": str(Path(module).resolve().parents[2])},
        cwd=project,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert child.returncode == 43, child.stderr
    assert git(project, "for-each-ref", "refs/factory") == b""

    recovered = worktree_input.capture(project, approved, key="lost")
    worktree_input.verify_pin(project, recovered)
    assert _owner(project) == owner
    assert git(project, "for-each-ref", "--format=%(refname)", "refs/factory") == (
        recovered.ref.encode() + b"\n"
    )


@pytest.mark.parametrize("alias", ["parent", "leaf"])
def test_pin_refuses_redirected_reflog(project: Path, tmp_path: Path, alias: str) -> None:
    sibling = tmp_path.resolve() / "outside git"
    sibling.mkdir()
    outside = sibling / "redirected"
    outside.write_bytes(b"")
    log = project / ".git/logs/refs/factory/input/worktree"
    log.parent.mkdir(parents=True)
    if alias == "parent":
        log.symlink_to(sibling, target_is_directory=True)
    else:
        log.mkdir()
        (log / outside.name).hardlink_to(outside)
    approved = worktree_input.preview(project)
    assert not approved.blocked
    before = _owner(project)
    with pytest.raises(Invalid, match="Unsafe checkout metadata"):
        worktree_input.capture(project, approved, key=outside.name)
    assert outside.read_bytes() == b""
    assert _owner(project) == before
    assert git(project, "for-each-ref", "refs/factory") == b""


@pytest.mark.skipif(os.name != "posix", reason="POSIX observer pipes and supervision")
@pytest.mark.parametrize("route", ["shared-source", "worktree-source", "worktree-installed"])
@pytest.mark.parametrize("condition", ["clean", "stale-module", "held-stdout", "stderr-limit"])
def test_local_observation_opens_exact_engine_and_bounds_its_child(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, condition: str
) -> None:
    root = project if route == "shared-source" else tmp_path / "bound checkout"
    root.mkdir(exist_ok=True)
    installed = route == "worktree-installed"
    engine = (
        tmp_path / "fixture installation" / "engine" if installed else root / ".factory/tooling"
    )
    module = engine / "factory/isolated_runs/receiver.py"
    module.parent.mkdir(parents=True)
    (module.parent / "__init__.py").touch()
    (module.parent.parent / "__init__.py").touch()
    executable = root / ".factory/.venv/bin/python"
    executable.parent.mkdir(parents=True)
    executable.symlink_to(sys.executable)

    request = ObservationRequest(
        source=FactSource(
            address=RunAddress(factory_id="fixture", run_id="run-123456789abc"),
            resource_id=str(root),
        ),
        next_fact=0,
        lease_ms=4_000,
    )
    ready = ReadyFrame(
        kind="ready",
        seq=0,
        payload=Ready(source=request.source, requested_start=0, protocol="factory-observation/1"),
    )
    view = ViewFrame(
        kind="view",
        seq=1,
        payload=View(
            control=ObservationView(run_id=request.source.address.run_id, process="unstarted"),
            artifact_head=0,
        ),
    )
    end = EndFrame(kind="end", seq=2, payload=End(reason="lease", sent_until=0))
    destination = root / "reader.pid"
    proceed = root / "allow-end"
    control = "/synthetic/receiver"
    expected = ("observe", control, *request.arguments())
    if installed:
        locations = Mock()
        locations.installation.engine = engine
        locations.installation.home.directory = engine.parent
        locations.project.checkout.root.directory = root
        locations.project.local_id = "fixture-owner"
        monkeypatch.setattr(worktree, "installed_interpreter", lambda _: executable)
        argv = worktree.installed_receiver_command(
            locations, "a" * 64, "observe", Path(control), *request.arguments(), verify_origin=True
        )
    else:
        argv = worktree.source_observation_command(control, *request.arguments())
    wrong = tmp_path / "wrong_receiver.py"
    if condition == "stale-module":
        module.symlink_to(wrong)
        target = wrong
    else:
        target = module
    target.write_text(
        "import os, sys, time\n"
        "from pathlib import Path\n"
        "def main():\n"
        f"    assert tuple(sys.argv[-4:]) == {expected!r}\n"
        f"    Path({str(destination)!r}).write_text(str(os.getpid()))\n"
        f"    os.write(1, {encode_observation_frame(ready)!r})\n"
        + ("    os.write(2, b's' * 8193)\n" if condition == "stderr-limit" else "")
        + f"    while not Path({str(proceed)!r}).exists(): time.sleep(.01)\n"
        + f"    os.write(1, {encode_observation_frame(view) + encode_observation_frame(end)!r})\n"
    )

    async def proof() -> None:
        async def execute(output: ObservationSession) -> int:
            return await pipe_receiver(output, argv, root, checkout_environment())

        async with observation_session(request, execute) as session:
            if condition == "stale-module":
                with pytest.raises(ObservationError, match="interrupted"):
                    await session.receive()
                assert not destination.exists()
                return
            if condition == "stderr-limit":
                with pytest.raises(ObservationError, match="limit"):
                    while await session.receive() is not None:
                        pass
                return
            assert await session.receive() == ready
            assert not proceed.exists() and destination.is_file()
            if condition == "held-stdout":
                return
            proceed.touch()
            assert await session.receive() == view
            assert await session.receive() == end
            assert await session.receive() is None

    with subprocess.Popen(("/bin/sleep", "30")) as writer:
        try:
            asyncio.run(proof())
            assert writer.poll() is None
            if destination.exists():
                with pytest.raises(ProcessLookupError):
                    os.kill(int(destination.read_text()), 0)
        finally:
            writer.kill()


@pytest.mark.skipif(os.name != "posix", reason="POSIX observer supervision")
@pytest.mark.parametrize("before_start", [True, False])
def test_supervisor_preserves_exit_across_interpreter_shutdown(
    tmp_path: Path, before_start: bool
) -> None:
    child = (sys.executable, "-c", "import os; print(os.getpid())")
    command = list(supervised_observer(sys.executable, child, 3, stdin=before_start))
    script = command.index("-c") + 1
    # Model a late interruption during Python shutdown, without racing a wall clock.
    command[script] = "import atexit, os\natexit.register(os._exit, 130)\n" + command[script]
    result = subprocess.run(
        command, cwd=tmp_path, stdin=subprocess.DEVNULL, capture_output=True, check=False
    )
    if before_start:
        assert result.returncode == SUPERVISED_CANCEL and not result.stdout
    else:
        assert result.returncode == 0
        with pytest.raises(ProcessLookupError):
            os.kill(int(result.stdout), 0)


@pytest.mark.skipif(os.name != "posix", reason="POSIX observer supervision")
def test_local_observation_reaps_prearm_reader_when_owner_dies(
    tmp_path: Path, record_property: Callable[[str, object], None]
) -> None:
    child = (
        "import os, time\n"
        "from pathlib import Path\n"
        "Path('reader').write_text(str(os.getpid()))\n"
        "time.sleep(7)\n"
    )
    dead_input = supervised_observer(sys.executable, (sys.executable, "-c", child), 2.7, stdin=True)
    refused = subprocess.run(dead_input, cwd=tmp_path, stdin=subprocess.DEVNULL, check=False)
    assert refused.returncode == SUPERVISED_CANCEL and not (tmp_path / "reader").exists()

    driver = f"""
import asyncio, sys
from pathlib import Path

from factory.contracts.runs import FactSource, RunAddress
from factory.isolated_runs.observation_stream import ObservationRequest
from factory.isolated_runs.observation_transport import observation_session, pipe_receiver

async def read():
    root = Path.cwd()
    request = ObservationRequest(
        source=FactSource(
            address=RunAddress(factory_id="fixture", run_id="run-123456789abc"),
            resource_id=str(root),
        ),
        next_fact=0,
        lease_ms=200,
    )
    async def execute(output):
        return await pipe_receiver(output, (sys.executable, "-c", {child!r}), root, None)
    async with observation_session(request, execute) as session:
        await session.receive()
asyncio.run(read())
"""
    marker = tmp_path / "reader"
    engine = str(Path(worktree.__file__).parents[2])
    with subprocess.Popen(
        (sys.executable, "-B", "-c", driver),
        cwd=tmp_path,
        env={**checkout_environment(), "PYTHONPATH": engine},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as owner:
        pid = None
        try:
            deadline = time.monotonic() + 6
            while not marker.exists() or not marker.read_text().strip():
                assert time.monotonic() < deadline and owner.poll() is None
                time.sleep(0.01)
            pid = int(marker.read_text())
            loss = time.monotonic()
            owner.kill()
            owner.wait(timeout=1)
            while True:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    pid = None
                    break
                assert time.monotonic() - loss < 0.75, "pre-arm reader outlived its supervisor"
                time.sleep(0.01)
            record_property("prearm_retirement_after_owner_loss_seconds", time.monotonic() - loss)
        finally:
            if owner.poll() is None:
                owner.kill()
            if pid is not None:
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
